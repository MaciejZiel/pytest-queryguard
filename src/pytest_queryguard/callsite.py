from __future__ import annotations

import functools
import inspect
import itertools
import json
import os
import sys
import sysconfig
import threading
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from types import CodeType, FrameType
from typing import Any, NamedTuple

from .events import CallSite, LoopSite


def _package_dir(name: str) -> str | None:
    module = sys.modules.get(name)
    file = getattr(module, "__file__", None)
    return str(Path(file).resolve().parent) + os.sep if file else None


# Packages whose frames are never the application's. pluggy is also where the
# walk for the callers stops (see _callers).
_HOOK_PACKAGE = "pluggy"
# Django, asgiref (its sync/async bridge) and Django REST framework are the
# libraries of the Django integration; only those already imported count.
_INTERNAL_PACKAGES = (
    "sqlalchemy",
    "pytest",
    "_pytest",
    _HOOK_PACKAGE,
    "django",
    "asgiref",
    "rest_framework",
)


def _compute_prefixes() -> tuple[str, ...]:
    paths: list[str | None] = [_package_dir(name) for name in _INTERNAL_PACKAGES]
    paths.append(str(Path(__file__).resolve().parent) + os.sep)
    for key in ("stdlib", "platstdlib"):
        path = sysconfig.get_paths().get(key)
        if path:
            paths.append(path.rstrip(os.sep) + os.sep)
            paths.append(str(Path(path).resolve()) + os.sep)
    return tuple(dict.fromkeys(os.path.normcase(p) for p in paths if p))


_prefixes: tuple[str, ...] | None = None
# filename -> internal?  A suite touches a few hundred files at most, and the
# answer never changes while the process runs, so each is classified once.
_internal: dict[str, bool] = {}


def _classify(filename: str) -> bool:
    global _prefixes
    if filename.startswith("<"):
        return True
    if _prefixes is None:
        _prefixes = _compute_prefixes()
    if os.path.normcase(filename).startswith(_prefixes):
        return True
    return in_installed_package(filename)


def in_installed_package(filename: str) -> bool:
    parts = Path(filename).parts
    return "site-packages" in parts or "dist-packages" in parts


def reset_internal() -> None:
    """Classify the files again: a library of ``_INTERNAL_PACKAGES`` was
    imported after the first classification (the Django integration)."""
    global _prefixes, _application_prefixes, _epoch
    _prefixes = None
    _application_prefixes = None
    _epoch += 1
    _internal.clear()
    _kinds.clear()
    _origins.clear()


def _is_internal(filename: str) -> bool:
    try:
        return _internal[filename]
    except KeyError:
        result = _internal[filename] = _classify(filename)
        return result


# code object -> is it a method of a Session subclass? A Session subclass in the
# application's code (SQLModel's, installed in editable mode, or an app's own
# override of execute()) is part of the session: every query of the test would
# otherwise share its `super().execute()` line as call site, and lookups made
# at different lines would look like one query line returning many rows.
# Decided once per code object, from the `self` of its first run: a mixin
# method shared by a Session subclass and another class keeps that answer.
# Keyed by id(): a code object's hash goes over its bytecode and constants,
# nested functions included, which is slow for a module's code. The code
# object is kept with the answer, so its id is not reused while it is there.
_session_methods: dict[int, tuple[CodeType, bool]] = {}
_SESSION_MODULE = "sqlalchemy.orm.session"
_MAX_SESSION_METHODS = 4096


def _session_classes() -> tuple[type, ...]:
    classes: list[type] = []
    # only modules already loaded: an instance of one has imported it
    for module_name, name in (
        ("sqlalchemy.orm.session", "Session"),
        ("sqlalchemy.ext.asyncio.session", "AsyncSession"),
    ):
        cls = getattr(sys.modules.get(module_name), name, None)
        if isinstance(cls, type):
            classes.append(cls)
    return tuple(classes)


def _is_session_method(frame: FrameType) -> bool:
    """Whether ``frame`` runs a method of a ``Session`` or ``AsyncSession`` subclass."""
    if _SESSION_MODULE not in sys.modules:
        return False  # no Session class exists yet (a Django project)
    if frame.f_code.co_name in _INLINED:
        frame = _outer(frame)  # a comprehension in the method, before 3.12
    code = frame.f_code
    known = _session_methods.get(id(code))
    if known is not None and known[0] is code:
        return known[1]
    result = False
    if code.co_argcount and code.co_varnames[0] == "self":
        try:
            this = frame.f_locals.get("self")
            result = isinstance(this, _session_classes())
        except Exception:  # noqa: BLE001  # a plugin bug must never break the user suite
            result = False
    if len(_session_methods) >= _MAX_SESSION_METHODS:
        _session_methods.clear()
    _session_methods[id(code)] = (code, result)
    return result


# What _parent_greenlet_frames gives when there is no parent greenlet: an
# exhausted iterator, shared, so the common case creates no generator.
_NO_FRAMES: Iterator[FrameType] = iter(())


# The first Python frame of every thread started by threading (and so by
# thread pools and asyncio.to_thread).
_THREAD_START = threading.Thread._bootstrap.__code__  # type: ignore[attr-defined]


def _in_thread_main_greenlet() -> bool:
    """Whether the stack ends at the start of a thread made by ``threading``.

    Such a stack is the thread's own main greenlet, which has no parent, so
    there are no frames above it to look for. Answering that without
    ``greenlet.getcurrent()`` matters: the call creates greenlet's state for
    the thread, which it then has to tear down when the thread ends, and on
    free-threaded CPython that teardown has crashed the process. A child
    greenlet (the sync code behind an async session) starts at its own
    function instead.
    """
    frame = sys._getframe(1)
    while frame.f_back is not None:
        frame = frame.f_back
    return frame.f_code is _THREAD_START


def _parent_greenlet_frames() -> Iterator[FrameType]:
    """Frames of the greenlets above the current one, innermost first.

    SQLAlchemy runs the sync code behind an async session in a child greenlet,
    so the awaiting user code is only reachable through the parent greenlet.
    """
    # greenlet comes with SQLAlchemy's async support; only used if already loaded.
    # Code running inside a SQLAlchemy greenlet has imported it already, while
    # an import here, after pytester purges sys.modules between runs, could
    # create a second greenlet module object next to the one SQLAlchemy uses.
    module = sys.modules.get("greenlet")
    if module is None or _in_thread_main_greenlet():
        return _NO_FRAMES
    try:
        parent = module.getcurrent().parent
    except Exception:  # noqa: BLE001  # a plugin bug must never break the user suite
        return _NO_FRAMES
    if parent is None:  # the main greenlet: what runs outside an async session
        return _NO_FRAMES
    return _greenlet_frames(parent)


def _greenlet_frames(parent: Any) -> Iterator[FrameType]:
    """The frames of ``parent`` and of the greenlets above it, innermost first."""
    try:
        while parent is not None:
            frame = parent.gr_frame
            if frame is not None:
                yield frame
            parent = parent.parent
    except Exception:  # noqa: BLE001  # a plugin bug must never break the user suite
        return


# (filename, line, function, (file, line, ...) of the callers shown) -> CallSite.
# A suite runs the same few hundred lines over and over, and CallSite is
# immutable, so one object per location and callers is shared instead of
# building a new one for every statement. Bounded, so generated code cannot
# grow it without limit. Emptied when a measurement starts
# (new_measurement()), so that the sites of each measurement are its own.
# The in-app mode passes a cache of each unit's own instead
# (find_callsite(sites)): its units overlap.
Sites = dict[tuple[str, int, str, tuple[object, ...]], CallSite]
_sites: Sites = {}
_MAX_SITES = 4096
DEFAULT_STACK_DEPTH = 3
_stack_depth = DEFAULT_STACK_DEPTH


def new_measurement() -> None:
    """Build each call site again, with its callers, the next time its line runs.

    The CallSite objects already handed out keep their callers: an outer
    measurement's events are not changed by an inner one starting.
    """
    global _epoch
    _epoch += 1
    _sites.clear()
    _view_sites.clear()
    _paths.clear()
    # _origins stays: an origin depends only on the frames' code and
    # instructions and on the test code, which empties it when it changes


def swap_stack_depth(depth: int) -> int:
    """Set how many callers are recorded per call site; return the previous value."""
    global _stack_depth
    old, _stack_depth = _stack_depth, depth
    return old


_hook_prefix: tuple[str, ...] | None = None
# unittest's files that call a test method, setUp() and tearDown(): the walk
# stops there as at pluggy's, also when no pluggy frame is above them
# (``manage.py test``, ``python -m unittest``), so the script that started the
# run (manage.py's main()) is never taken for the application.
_TEST_CALLERS = ("case.py", "async_case.py")


def _hook_caller() -> tuple[str, ...]:
    """The directory of pluggy, which calls the test function and the fixtures,
    and the files of unittest that call a test case's methods."""
    global _hook_prefix
    if _hook_prefix is None:
        prefixes = [_package_dir(_HOOK_PACKAGE) or ""]
        # from the standard library's folder: unittest need not be imported
        # yet, and importing it here would import asyncio
        unittest_dir = Path(sysconfig.get_paths()["stdlib"]) / "unittest"
        for name in _TEST_CALLERS:
            file = unittest_dir / name
            prefixes += [str(file), str(file.resolve())]
        _hook_prefix = tuple(
            dict.fromkeys(os.path.normcase(prefix) for prefix in prefixes if prefix)
        )
    return _hook_prefix


# Before 3.12 a list, dict or set comprehension runs in a frame of its own,
# called by the function it is written in, at the same place (PEP 709 inlined
# them). Reports name that function, as they do on 3.12 and later.
_INLINED = (
    frozenset({"<listcomp>", "<dictcomp>", "<setcomp>"})
    if sys.version_info < (3, 12)
    else frozenset()
)


def _outer(frame: FrameType) -> FrameType:
    """The frame of the function a comprehension is written in, or ``frame``."""
    while frame.f_code.co_name in _INLINED:
        back = frame.f_back
        if back is None or back.f_code.co_filename != frame.f_code.co_filename:
            break
        frame = back
    return frame


def _app_frames(frame: FrameType | None) -> Iterator[FrameType]:
    """The application frames from ``frame`` outwards.

    A comprehension's frame (before 3.12) is given as the function it is
    written in. The walk ends at the first pluggy frame: the hook call that
    ran the test or the fixture. Above it is pytest itself and its console
    script.
    """
    stop = _hook_caller()
    while frame is not None:
        code = frame.f_code
        if stop and os.path.normcase(code.co_filename).startswith(stop):
            return
        if not _is_internal(code.co_filename) and not _is_session_method(frame):
            if code.co_name in _INLINED:
                frame = _outer(frame)
            yield frame
        frame = frame.f_back


def _callers(frame: FrameType | None, depth: int) -> tuple[CallSite, ...]:
    """Up to ``depth`` application frames from ``frame`` outwards."""
    return tuple(
        CallSite(
            filename=app.f_code.co_filename,
            lineno=app.f_lineno,
            function=app.f_code.co_name,
        )
        for app in itertools.islice(_app_frames(frame), depth)
    )


# Per application frame, innermost first: (filename, line, first line of the
# function, whether frames of other code lie between it and the application
# frame it called). The first line tells two functions of one file apart, and
# the last item a direct call from a framework's dispatch (detectors._dispatched).
Entry = tuple[tuple[str, int, int, bool], ...]
_MAX_ENTRY_LINES = 64


def find_entry() -> Entry | None:
    """The application lines the running statement came from, up to the test.

    ``(filename, line, first line of the function, called through other
    code)`` of each application frame (see ``Entry``), innermost first, as ``_app_frames`` walks them, through the parent
    greenlets of an async session.
    A function that is on the stack more than once (recursion) is kept at its
    innermost frame only, so each depth of a recursive walk has the same
    lines. Two units of work begun from the same lines are passes of one loop
    (or tasks of one fan-out); begun from different lines, they may be calls
    on separate lines. None when no application frame is found.
    """
    return _site_origin(sys._getframe(1), None, False)[1].path


class Origin(NamedTuple):
    """Where a statement or a load came from (``find_origin``).

    ``path`` is the lines of ``find_entry``: two statements with the same
    path are passes of one loop, two with different paths may be calls on
    separate lines. ``entry`` is the end of the path that is test code: the
    lines of the test (and its helpers) that called the application; None
    when the test code called no application code (``test_code``) or none of
    the path is test code (a thread of the application). ``test_code`` is True when every
    application frame is test code (see TestCode): a statement or load of
    the test itself, not of the application. ``call`` numbers the call that
    test code made into the application (see _call_number): two statements
    with the same number ran in one call, two with different numbers in two
    calls, a pass of a loop in the test each; None when ``entry`` is None.
    """

    path: Entry | None = None
    entry: Entry | None = None
    test_code: bool = False
    call: int | None = None


NO_ORIGIN = Origin()


def find_origin() -> Origin:
    """The origin of the running statement or load; see Origin."""
    return _site_origin(sys._getframe(1), None, False)[1]


def find_site_origin(sites: Sites | None = None) -> tuple[CallSite | None, Origin]:
    """``find_callsite(sites)`` and ``find_origin()`` in one walk of the stack."""
    return _site_origin(sys._getframe(1), _sites if sites is None else sites, True)


def _site_origin(
    first: FrameType, sites: Sites | None, want_site: bool
) -> tuple[CallSite | None, Origin]:
    """(call site, origin): see find_callsite and find_origin.

    One walk from ``first`` outwards, through the parent greenlets when the
    walk did not reach the test: the first application frame is the call
    site, as ``_first_external`` finds it; the application frames from there
    up to the hook call that ran the test, as ``_app_frames`` walks them, are
    the origin (``_origin``). It is ``NO_ORIGIN`` when no application frame
    is found before that hook.
    """
    skipped: FrameType | None = None  # the first method of a Session subclass
    walking = True  # before the hook call that ran the test
    library = False  # a _LIBRARY frame since the statement
    dispatched: FrameType | None = None  # a _DISPATCH frame, see _site_at
    handed = False  # a _HANDOVER frame
    kinds = _kinds
    internal = _INTERNAL
    frame: FrameType | None = first
    parents: Iterator[FrameType] | None = None
    while True:
        if frame is None:
            # the end of this greenlet's stack: the awaiting code of an async
            # session is in the parent greenlets
            if parents is None:
                parents = _parent_greenlet_frames()
            frame = next(parents, None)
            if frame is None:
                break
        filename = frame.f_code.co_filename
        try:
            kind = kinds[filename]
        except KeyError:
            kind = _kind(filename)
        if kind == internal:  # most frames: SQLAlchemy's, between it and the app
            frame = frame.f_back
            continue
        if kind:
            if kind & _SPECIAL:
                special = _special_kind(frame)
                if special == _HANDOVER:
                    handed = True
                elif special == _DISPATCH and dispatched is None:
                    dispatched = frame
                kind ^= _SPECIAL
            if kind == _HOOK and walking:
                walking = False
                if not want_site:
                    break
            elif kind == _LIBRARY and not _is_session_method(frame):
                # an installed Session subclass (SQLModel's exec()) is part of
                # the session, not an application installed in site-packages
                library = True
            frame = frame.f_back
            continue
        if _is_session_method(frame):
            if skipped is None:
                skipped = frame
            frame = frame.f_back
            continue
        if sites is None:
            site = None
        elif walking:
            site = _site_at(frame, dispatched, handed, sites)
        else:
            site = _site(frame, sites)
        if not walking:
            return site, NO_ORIGIN  # found above the test: no call path
        origin = _origin(frame, library, parents, first)
        if handed and _handover_origin is not None:
            awaited = _handover_origin()
            if awaited is not None:
                origin = _joined(awaited, origin, first, frame)
        return site, origin
    if skipped is not None and sites is not None:
        return _site(skipped, sites), NO_ORIGIN
    return None, NO_ORIGIN


def _joined(
    awaited: Origin, waiting: Origin, first: FrameType, start: FrameType
) -> Origin:
    """The origin of a call that a coroutine handed over to this thread.

    ``awaited`` is that of the coroutine, up to its event loop; ``waiting``
    that of the frames of this thread below the call, which wait for the loop
    (asgiref's ``async_to_sync()`` runs it in another thread, and the calls it
    hands over in this one). ``first`` and ``start`` as in _callee. When the
    coroutine has no line of the test above it, the test is in ``waiting``.
    """
    path = _intern(((awaited.path or ()) + (waiting.path or ()))[:_MAX_ENTRY_LINES])
    if awaited.test_code or awaited.entry is not None:
        test = awaited.test_code and waiting.test_code
        return awaited._replace(path=path, test_code=test)
    if not waiting.test_code:
        return waiting._replace(path=path)
    # the test's line called async_to_sync()
    call = None
    if _track_calls:
        callee = _callee(first, start)
        if callee is not None:
            call = _call_number(callee)
    return Origin(path, waiting.path, False, call)


def _origin(
    start: FrameType,
    library: bool,
    parents: Iterator[FrameType] | None,
    first: FrameType | None = None,
) -> Origin:
    """The origin of the frames from ``start``, the first application frame,
    up to the hook call that ran the test; ``library`` tells whether a
    _LIBRARY frame lies between it and the statement, ``first`` is the
    frame the walk began at (see _callee).

    The origin depends on nothing but the code objects of those frames and
    the instruction each one is at (and ``library``), so it is looked up by
    them in ``_origins``: the passes of a loop find the one the first pass
    made, without classifying the frames and their lines again. The key
    holds the id() of each code object; the entry keeps the code objects, so
    those ids are not reused while it is there.
    """
    frames: list[FrameType] = []
    key: list[object] = [library]
    kinds = _kinds
    hook = _HOOK
    frame: FrameType | None = start
    while True:
        if frame is None:
            if parents is None:
                parents = _parent_greenlet_frames()
            frame = next(parents, None)
            if frame is None:
                break
        code = frame.f_code
        try:
            kind = kinds[code.co_filename]
        except KeyError:
            kind = _kind(code.co_filename)
        if kind == hook:
            break
        frames.append(frame)
        key.append(id(code))
        key.append(frame.f_lasti)
        frame = frame.f_back
    signature = tuple(key)
    known = _origins.get(signature)
    if known is not None:
        _, origin, call = known
    else:
        origin, call = _classify_frames(frames, library)
        if len(_origins) >= _MAX_ORIGINS:
            _origins.clear()
        _origins[signature] = (tuple(f.f_code for f in frames), origin, call)
    if call is None or not _track_calls:
        return origin
    if call == _CALLEE:
        callee = _callee(first, start)
        if callee is None:
            return origin
        return origin._replace(call=_call_number(callee))
    return origin._replace(call=_call_number(frames[call]))


# Origin.call of a test line that called an installed application (or a
# framework that runs it) directly: the frame it called is inward of the
# first application frame, see _callee.
_CALLEE = -1


def _callee(first: FrameType | None, start: FrameType) -> FrameType | None:
    """The frame of the call that ``start``, a line of test code, made on the
    way to ``first``: the outermost frame between them that is not of a test
    tool (_TEST_LIBRARIES). None when ``start`` is in another greenlet, or
    the frame is a generator (see _classify_frames)."""
    found: FrameType | None = None
    frame = first
    while frame is not None and frame is not start:
        if not _test_tool(frame.f_code.co_filename):
            found = frame
        frame = frame.f_back
    if frame is None or found is None or found.f_code.co_flags & _GENERATOR:
        return None
    return found


# filename -> is it a file of a test tool (_TEST_LIBRARIES)?
_test_tools: dict[str, bool] = {}


def _test_tool(filename: str) -> bool:
    try:
        return _test_tools[filename]
    except KeyError:
        if len(_test_tools) >= _MAX_KINDS:
            _test_tools.clear()
        result = _test_tools[filename] = _installed_top(filename) in _TEST_LIBRARIES
        return result


# Whether statements record the call that test code made into the
# application (Origin.call): only the test-code split reads it
# (queryguard_test_code "off" or "warn"; set_track_calls).
_track_calls = False
_call_numbers = itertools.count(1)


def set_track_calls(on: bool) -> bool:
    """Record Origin.call or not; return the previous setting."""
    global _track_calls
    old, _track_calls = _track_calls, on
    return old


class _Mark:
    """What is known of one frame while it runs, kept on the frame (_mark)."""

    __slots__ = ("call", "callers", "frame", "traced", "view")

    def __init__(self, frame: FrameType) -> None:
        self.frame = id(frame)
        # the trace function the frame had: coverage's, or a debugger's
        self.traced: Callable[..., Any] | None = frame.f_trace
        # the number of the call that test code made into the application
        self.call = 0
        # (_epoch, instruction, stack depth, callers' part of the key), see _site
        self.callers: tuple[int, int, int, tuple[object, ...]] | None = None
        # (_epoch, sites cache, site), see _view_site
        self.view: tuple[int, Sites, CallSite] | None = None

    def __call__(self, frame: FrameType, event: str, arg: Any) -> None:
        """Pass a trace event on, as Python does: what the trace function
        returns is the next one of this frame, None keeps it. Returning None
        here keeps the mark."""
        if self.traced is not None:
            self.traced = self.traced(frame, event, arg) or self.traced

    def __bool__(self) -> bool:
        """Whether the frame is traced: pdb sets its own function on the
        frames that have none."""
        return self.traced is not None

    def __del__(self) -> None:
        """Go back on the frame when a trace function took the place of the
        mark: Python sets one each time a traced coroutine goes on after an
        ``await``, and pdb.set_trace() on every frame of the stack. A frame
        that ended is not on the stack any more, and its id is not reused yet.
        """
        if sys.gettrace() is None:
            return
        frame: FrameType | None = sys._getframe(1)
        while frame is not None and id(frame) != self.frame:
            frame = frame.f_back
        if frame is not None and type(frame.f_trace) is not _Mark:
            mark = _Mark(frame)
            mark.call = self.call
            frame.f_trace = mark


# A mark's callers and view count only while this is the same: a new number
# when a measurement starts or what is application code changes.
_epoch = 0


def _mark(frame: FrameType) -> _Mark:
    """The mark of ``frame``, made on first use.

    It is stored in ``f_trace``, the one attribute of a frame that takes any
    object, and goes away with the frame. A cache that holds the frame instead
    keeps the locals of the application alive after the call: a Session then
    answers the test's next ``get()`` with the old object, where it would have
    read the row. A trace function that is there already goes on being called,
    through the mark.
    """
    mark = frame.f_trace
    if type(mark) is not _Mark:
        mark = frame.f_trace = _Mark(frame)
    return mark


def _call_number(frame: FrameType) -> int:
    """The number of the call whose frame is ``frame``: the same for every
    statement of one call, a new one for the next call (the next pass of a
    loop in the test). A generator is never a call here (_classify_frames).
    """
    mark = _mark(frame)
    if not mark.call:
        mark.call = next(_call_numbers)
    return mark.call


def _classify_frames(
    frames: list[FrameType], library: bool
) -> tuple[Origin, int | None]:
    """The origin of ``frames`` (see ``_origin``), innermost first, the
    index in ``frames`` of the frame of the call that test code made into the
    application: the frame the innermost line of ``entry`` called, past the
    frames of test tools (factory_boy's ``create_batch()`` makes a call per
    object). _CALLEE when that frame is inward of ``frames`` (the test's
    line called an installed package), None when there is no ``entry``."""
    lines: list[tuple[str, int, int, bool]] = []
    entry: list[tuple[str, int, int, bool]] = []  # the test lines since the last other
    first_entry = 0  # the index of the innermost frame of ``entry``
    seen: set[int] = set()  # id() of the code objects: they are on the stack
    test = True
    gap = True  # a frame not of the application since the last line
    kinds = _kinds
    for index, frame in enumerate(frames):
        code = frame.f_code
        filename = code.co_filename
        kind = kinds.get(filename)
        if kind is None:
            kind = _kind(filename)
        if kind:
            gap = True
            if kind & ~_SPECIAL == _LIBRARY and not _is_session_method(frame):
                library = True
            continue
        if _is_session_method(frame):
            gap = True
            continue
        if code.co_name in _INLINED:
            frame = _outer(frame)  # the function it is written in
            code = frame.f_code
        ours = _in_test_code(filename, frame)
        if not ours or library:
            # a library between this test frame and the statement may be
            # the application, installed in site-packages: not the test's
            test = False
            entry.clear()
            library = False
        if id(code) not in seen:
            seen.add(id(code))
            line = (filename, frame.f_lineno, code.co_firstlineno, gap)
            gap = False
            if len(lines) < _MAX_ENTRY_LINES:
                lines.append(line)
            if ours and len(entry) < _MAX_ENTRY_LINES:
                if not entry:
                    first_entry = index
                entry.append(line)
    if not lines:
        return NO_ORIGIN, None
    if test or not entry:
        return Origin(_intern(tuple(lines)), None, test), None
    if first_entry == 0:
        # the test's line called the installed package between it and the
        # statement directly: that call is inward of these frames
        return Origin(_intern(tuple(lines)), _intern(tuple(entry)), False), _CALLEE
    call = next(
        (
            i
            for i in range(first_entry - 1, -1, -1)
            if _installed_top(frames[i].f_code.co_filename) not in _TEST_LIBRARIES
        ),
        None,
    )
    # a generator is resumed by each pass of the loop that reads it: one call
    # of the application, whatever the test's loop does
    if call is not None and frames[call].f_code.co_flags & _GENERATOR:
        call = None
    return (
        Origin(_intern(tuple(lines)), _intern(tuple(entry)), False),
        call,
    )


_GENERATOR = (
    inspect.CO_GENERATOR | inspect.CO_ASYNC_GENERATOR | inspect.CO_ITERABLE_COROUTINE
)
_SUSPENDABLE = _GENERATOR | inspect.CO_COROUTINE


def _installed_top(filename: str) -> str | None:
    """The top-level package (or module) of an installed file, else None."""
    parts = Path(filename).parts
    for i, part in enumerate(parts[:-1]):
        if part in _INSTALLED:
            return parts[i + 1].removesuffix(".py")
    return None


# (library, id(code), f_lasti, ...) of the frames from the first application
# frame up to the test -> (their code objects, the Origin, the index of the
# call's frame), see _origin. Kept across measurements; emptied when the test
# code changes, and all at once when full.
_origins: dict[tuple[object, ...], tuple[tuple[CodeType, ...], Origin, int | None]] = {}
# A suite runs a few thousand distinct stacks; kept across tests, so the
# stacks of each test are classified once (django-cms: 57 % misses at 1024
# when it was emptied for every test).
_MAX_ORIGINS = 4096


# filename -> _APP, _INTERNAL, _HOOK for pluggy's, where the walk for the
# origin stops (as _app_frames does), _LIBRARY for an installed package that
# may be the application itself, or _PACKAGE for any other installed package:
# one lookup per frame of the walk. A statement that test code reaches through
# a _LIBRARY frame is not the test code's own. An installed package is
# _LIBRARY when it is the project's own package installed non-editable (tox;
# see _may_be_the_application) or a framework that runs the project's
# declarative code (_FRAMEWORKS, and the parts of Django and DRF in
# _RUNS_THE_APPLICATION). Any other one (a settings store, an audit log's
# signal receivers) is a library the code uses, as the ORM is: _PACKAGE,
# which tells the test code apart as _INTERNAL does. The packages of
# _TEST_LIBRARIES (factories, fake data) are test tools, plain _INTERNAL.
_kinds: dict[str, int] = {}
_MAX_KINDS = 4096
_APP, _INTERNAL, _HOOK, _LIBRARY, _PACKAGE = 0, 1, 2, 3, 4
# A flag on the kind of an internal file that holds a function of _special:
# its frames are looked up there, the others' need not be.
_SPECIAL = 8
_TEST_LIBRARIES = frozenset(
    {
        "factory",
        "polyfactory",
        # Django's test-data builders: model_bakery (formerly model_mommy),
        # mixer and django-dynamic-fixture (its "ddf" package only re-exports)
        "model_bakery",
        "model_mommy",
        "mixer",
        "django_dynamic_fixture",
        "faker",
        "greenlet",
        "anyio",
        "sniffio",
        "xdist",
    }
)
_INSTALLED = ("site-packages", "dist-packages")
# Installed frameworks that run the project's code from declarations, with
# no line of the project on the stack: a request through a test client (a
# response model serialized after the endpoint returned, an admin page of a
# model), a GraphQL query whose fields resolve with the default resolvers.
# Their frames are _LIBRARY, as those of an installed application.
_FRAMEWORKS = frozenset(
    {
        # requests (the test clients of these run the application)
        "starlette",
        "fastapi",
        "flask",
        "werkzeug",
        "quart",
        "litestar",
        "falcon",
        "pyramid",
        "aiohttp",
        "sanic",
        "tornado",
        "bottle",
        "cherrypy",
        "connexion",
        "blacksheep",
        "emmett",
        "robyn",
        "ninja",
        "ninja_extra",
        # admin sites built from the models
        "sqladmin",
        "starlette_admin",
        "flask_admin",
        "flask_appbuilder",
        # GraphQL: graphql-core runs the resolvers of graphene, strawberry
        # and ariadne
        "graphql",
        "graphene",
        "graphene_django",
        "strawberry",
        "strawberry_django",
        "ariadne",
    }
)
# The modules of Django and DRF that serve a request or call a view: request
# handling, views (generic ones included), the admin, DRF's views. A generic
# view with a class-level queryset, its nested serializer or its template runs
# no line of the project, yet its statements are the application's, not the
# test's: as for an installed package (_LIBRARY), a statement that test code
# reaches through them is not the test code's own. The rest of Django and DRF
# (the ORM, a serializer or template the test uses itself, the test client's
# login) stays _INTERNAL.
_RUNS_THE_APPLICATION = (
    ("django", "core/handlers/"),
    ("django", "views/"),
    ("django", "contrib/admin/"),
    ("rest_framework", "views.py"),
    ("rest_framework", "generics.py"),
    ("rest_framework", "mixins.py"),
    ("rest_framework", "viewsets.py"),
)
_application_prefixes: tuple[str, ...] | None = None


def _package_dirs(name: str) -> list[str]:
    """The folder of an imported package, as imported and resolved."""
    file = getattr(sys.modules.get(name), "__file__", None)
    if not file:
        return []
    return [str(Path(file).parent) + os.sep, str(Path(file).resolve().parent) + os.sep]


def _runs_the_application(filename: str) -> bool:
    global _application_prefixes
    prefixes = _application_prefixes
    if prefixes is None:
        folders = {
            package: _package_dirs(package)
            for package in {package for package, _ in _RUNS_THE_APPLICATION}
        }
        prefixes = tuple(
            dict.fromkeys(
                os.path.normcase(folder + part.replace("/", os.sep))
                for package, part in _RUNS_THE_APPLICATION
                for folder in folders[package]
            )
        )
        # kept once both are imported: DRF may be first imported by the
        # URLconf, in the first request (each file is classified once)
        if all(folders.values()):
            _application_prefixes = prefixes
    return os.path.normcase(filename).startswith(prefixes)


def _kind(filename: str) -> int:
    kind = _APP
    if _is_internal(filename):
        stop = _hook_caller()
        if stop and os.path.normcase(filename).startswith(stop):
            kind = _HOOK
        elif _known_library(filename):
            kind = _LIBRARY if _runs_the_application(filename) else _INTERNAL
        else:
            kind = _LIBRARY if _may_be_the_application(filename) else _PACKAGE
        if filename in _special_files:
            kind |= _SPECIAL
    if len(_kinds) >= _MAX_KINDS:
        _kinds.clear()
    _kinds[filename] = kind
    return kind


def of_the_project(filename: str) -> bool:
    """Whether a file is the project's: not of the standard library
    (``unittest.TestCase.setUp()``) or the plugin, nor of an installed package,
    unless that is the project's own (TestCode.packages)."""
    if filename.startswith("<"):
        return False
    if not in_installed_package(filename):
        return not _is_internal(filename)
    return _installed_top(filename) in (_test_code.packages() or ())


def _may_be_the_application(filename: str) -> bool:
    """Whether an installed file that is no known library may be the
    application: a framework that runs it (_FRAMEWORKS), or the project's
    own package, installed into site-packages from the source in pytest's
    rootdir (TestCode.packages). Without a rootdir, any installed package."""
    top = _installed_top(filename)
    if top is None or top in _FRAMEWORKS:
        return True
    packages = _test_code.packages()
    return packages is None or top in packages


def _known_library(filename: str) -> bool:
    """Whether an internal file is SQLAlchemy, pytest, the standard library,
    the plugin or a test tool, rather than any installed package."""
    if filename.startswith("<"):
        return True
    # site-packages first: in a virtual environment the standard library's
    # "platstdlib" prefix can be the venv's lib/pythonX.Y, which holds
    # site-packages, so every installed package would match it
    top = _installed_top(filename)
    if top is not None:
        # the ORMs and their libraries also when imported after the
        # prefixes were computed (DRF, first imported by a URLconf)
        return (
            top in _TEST_LIBRARIES
            or top in _INTERNAL_PACKAGES
            or top.startswith(("pytest", "_pytest"))
        )
    return True


def _intern(lines: Entry) -> Entry:
    path = _paths.get(lines)
    if path is None:
        if len(_paths) >= _MAX_PATHS:
            _paths.clear()
        path = _paths[lines] = lines
    return path


# The call paths of the current measurement (find_origin), so the statements
# of one loop share one tuple. Emptied with the call sites (new_measurement).
_paths: dict[Entry, Entry] = {}
_MAX_PATHS = 4096


class TestCode:
    """Which files are the test suite's own code, for one pytest session.

    ``root`` is pytest's rootdir. A file is test code when it is a
    ``conftest.py``, a test module the session collected (``files``), a file
    below a directory named ``tests`` or ``test`` inside the rootdir, or a
    module that defines a factory_boy or polyfactory factory class. The
    rootdir itself counts as such a directory when it is named so and is not
    the project's root (``tests/pytest.ini``, or pytest run from inside
    ``tests/`` with no configuration file).
    """

    __test__ = False  # not a test class, for pytest's collection

    def __init__(self, root: str | None = None) -> None:
        self.root = (
            os.path.normcase(os.path.realpath(root)).rstrip(os.sep) + os.sep
            if root
            else None
        )
        self.root_is_tests = self.root is not None and _tests_rootdir(self.root)
        self.files: set[str] = set()
        self._fixture_files: set[str] = set()
        self.known: dict[str, bool] = {}  # filename -> test code?
        self._packages: frozenset[str] | None = None

    def packages(self) -> frozenset[str] | None:
        """The names of the project's own top-level packages and modules: an
        installed package of one of these names is the project, installed
        non-editable (tox, ``pip install .``). They are the packages and
        ``.py`` files in the rootdir and in its ``src`` folder (in the
        project's root and its ``src`` when the rootdir is its tests
        folder), and those of the installed distributions that were
        installed from a path inside the project (PEP 610's
        ``direct_url.json``: tox's wheel, a package of a monorepo). None
        without a rootdir."""
        if self.root is None:
            return None
        if self._packages is None:
            root = self.root.rstrip(os.sep)
            if self.root_is_tests:
                root = os.path.dirname(root)
            names: set[str] = set()
            for folder in (root, os.path.join(root, "src")):
                names.update(_source_packages(folder))
            names.update(_installed_from(root + os.sep))
            self._packages = frozenset(names)
        return self._packages

    def add_files(self, paths: Iterable[str]) -> None:
        """Add the collected test modules (absolute paths)."""
        self.files.update(os.path.normcase(os.path.realpath(p)) for p in paths)
        self.known.clear()
        _origins.clear()

    def add_fixture_file(self, filename: str) -> None:
        """Add the module of a measured fixture (one of ``pytest_plugins``)."""
        if filename not in self._fixture_files:
            self._fixture_files.add(filename)
            self.add_files((filename,))

    def classify(self, filename: str, frame: FrameType) -> bool:
        if os.path.basename(filename) == "conftest.py":
            return True
        path = os.path.normcase(os.path.realpath(filename))
        if path in self.files:
            return True
        root = self.root
        if root is not None and path.startswith(root):
            if self.root_is_tests:
                return True
            folders = path[len(root) :].split(os.sep)[:-1]
            if any(folder in _TEST_FOLDERS for folder in folders):
                return True
        return _defines_factory(frame.f_globals)


def _source_packages(folder: str) -> set[str]:
    """The modules and packages (a folder with ``.py`` files) in ``folder``."""
    names: set[str] = set()
    try:
        with os.scandir(folder) as found:
            entries = list(found)
    except OSError:
        return names
    for item in entries:
        name = item.name
        if name.startswith("."):
            continue
        if name.endswith(".py"):
            names.add(name[:-3])
        elif item.is_dir() and _has_python(item.path):
            names.add(name)
    return names


def _has_python(folder: str) -> bool:
    try:
        # closed also when any() stops early: an open iterator is a
        # ResourceWarning in some later test of the user's
        with os.scandir(folder) as entries:
            return any(
                entry.name.endswith(".py") or entry.is_dir() for entry in entries
            )
    except OSError:
        return False


def _installed_from(root: str) -> set[str]:
    """The top-level names of the distributions installed from a file or
    folder inside ``root`` (normalised, ending in a separator)."""
    names: set[str] = set()
    try:
        from importlib import metadata
        from urllib.parse import urlparse
        from urllib.request import url2pathname

        for dist in metadata.distributions():
            text = dist.read_text("direct_url.json")
            if not text or '"file:' not in text:
                continue
            url = json.loads(text).get("url", "")
            parsed = urlparse(url)
            if parsed.scheme != "file":
                continue
            # file:///C:/x on Windows, a UNC share as file://server/share
            local = url2pathname(parsed.path)
            if parsed.netloc and parsed.netloc != "localhost":
                local = f"{os.sep}{os.sep}{parsed.netloc}{local}"
            path = os.path.normcase(os.path.realpath(local))
            if not (path + os.sep).startswith(root):
                continue
            top = dist.read_text("top_level.txt")
            if top:
                names.update(line.strip() for line in top.splitlines() if line.strip())
                continue
            for file in dist.files or ():
                part = file.parts[0] if file.parts else ""
                if part.endswith(".py"):
                    names.add(part[:-3])
                elif (
                    len(file.parts) > 1
                    and part not in ("..", "__pycache__")
                    and not part.endswith((".dist-info", ".egg-info", ".data"))
                ):
                    names.add(part)
    except Exception:  # noqa: BLE001  # odd metadata: the folders alone
        return names
    return names


_TEST_FOLDERS = frozenset({"tests", "test"})
# What a project's root holds: a rootdir named "tests" is the tests folder of
# a project only when it holds none of them and the folder above it holds one.
# A repository checked out into a folder named "test", or an application
# copied to /test in a container without them, is not all test code.
_PROJECT_MARKERS = (".git", "pyproject.toml", "setup.py", "setup.cfg", "tox.ini")


def _has_marker(path: str) -> bool:
    return any(os.path.exists(os.path.join(path, m)) for m in _PROJECT_MARKERS)


def _tests_rootdir(root: str) -> bool:
    """Whether the rootdir (normalised, ending in a separator) is a project's
    tests folder rather than the project's root."""
    path = root.rstrip(os.sep)
    if os.path.basename(path) not in _TEST_FOLDERS:
        return False
    parent = os.path.dirname(path)
    return parent != path and not _has_marker(path) and _has_marker(parent)


# (module, class) of the base factory classes of factory_boy and polyfactory
_FACTORY_BASES = (
    ("factory.base", "BaseFactory"),
    ("polyfactory.factories.base", "BaseFactory"),
)


def _defines_factory(namespace: dict[str, object]) -> bool:
    """Whether the module of these globals defines a factory class itself."""
    bases = tuple(
        cls
        for cls in (
            getattr(sys.modules.get(module), name, None)
            for module, name in _FACTORY_BASES
        )
        if isinstance(cls, type)
    )
    if not bases:
        return False
    module = namespace.get("__name__")
    try:
        for value in list(namespace.values()):
            if (
                isinstance(value, type)
                and value.__module__ == module
                and issubclass(value, bases)
            ):
                return True
    except Exception:  # noqa: BLE001  # odd module namespaces: not a factory module
        return False
    return False


_test_code = TestCode()


def swap_test_code(new: TestCode) -> TestCode:
    """Set the test code of the running session; return the previous one."""
    global _test_code
    old, _test_code = _test_code, new
    _origins.clear()
    _kinds.clear()  # the project's packages are the rootdir's (_LIBRARY)
    return old


def _in_test_code(filename: str, frame: FrameType) -> bool:
    test_code = _test_code
    known = test_code.known
    try:
        return known[filename]
    except KeyError:
        if len(known) >= _MAX_KINDS:
            known.clear()
        result = known[filename] = test_code.classify(filename, frame)
        return result


_MAX_READ_PATH = 32


def outer_frame_id() -> int:
    """The id() of the first frame outwards from the caller that is not of an
    internal library: the application's line (or the library's, or the
    hook's) that the statement or load came from. While that frame runs, two
    calls that give the same id have the same stack from there outwards."""
    kinds = _kinds
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        filename = frame.f_code.co_filename
        try:
            kind = kinds[filename]
        except KeyError:
            kind = _kind(filename)
        if kind & ~_SPECIAL != _INTERNAL:
            return id(frame)
        frame = frame.f_back
    return 0


def thread_of_test_code() -> bool:
    """Whether the running thread runs a function of test code: the outermost
    frame of its stack that is not a library's (the thread's target, or the
    task a pool thread runs) is test code. False in the main thread.

    Looked up at each call, not once per thread: a pool thread runs the
    test's tasks and the application's in turn. A thread whose target is a
    function of the application, though test code started it
    (``Thread(target=place_order)``), is the application's.
    """
    if threading.get_ident() == threading.main_thread().ident:
        return False
    outermost: FrameType | None = None
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        if not _is_internal(frame.f_code.co_filename):
            outermost = frame
        frame = frame.f_back
    return outermost is not None and _in_test_code(
        outermost.f_code.co_filename, outermost
    )


def read_path() -> tuple[tuple[str, int], ...]:
    """The application lines from the caller outwards, as (file, line).

    Up to the pluggy frame that ran the test or the fixture (see _callers).
    A line is kept once (recursion repeats the line of its call: every depth
    of one walk gets the same path), and of a deeper stack the outermost 32
    lines are kept: those near the test are the ones two calls differ in.
    """
    found: dict[tuple[str, int], None] = {}
    kinds = _kinds  # one lookup per frame, as _origin's walk
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        filename = frame.f_code.co_filename
        try:
            kind = kinds[filename]
        except KeyError:
            kind = _kind(filename)
        if kind == _APP:
            found[(filename, frame.f_lineno)] = None
        elif kind & ~_SPECIAL == _HOOK:
            break
        frame = frame.f_back
    path = tuple(found)
    return path[-_MAX_READ_PATH:]


def _site(frame: FrameType, sites: Sites) -> CallSite:
    code = frame.f_code
    name = code.co_name
    outer = _outer(frame) if name in _INLINED else frame
    # keyed by the callers shown too: a line reached along two paths (a
    # to_entity() helper called by create() and by a search loop, directly or
    # through a shared helper) gets the callers of each, not those of
    # whichever ran first
    back = outer.f_back
    apps: list[FrameType] | None = None
    # A frame that is not a generator's or a coroutine's runs once, so while
    # it is at the same instruction the frames above it are those it had: a
    # loop's statements skip the walk. Not for the in-app mode's caches.
    mark = None
    if sites is _sites and back is not None and not back.f_code.co_flags & _SUSPENDABLE:
        mark = _mark(back)
    last = None if mark is None else mark.callers
    if (
        last is not None
        and back is not None
        and last[0] == _epoch
        and last[1] == back.f_lasti
        and last[2] == _stack_depth
    ):
        callers = last[3]
    else:
        apps = _caller_frames(back, _stack_depth)
        found: list[object] = []
        for app in apps:
            found.append(app.f_code.co_filename)
            found.append(app.f_lineno)
        callers = tuple(found)
        if mark is not None and back is not None:
            mark.callers = (_epoch, back.f_lasti, _stack_depth, callers)
    key = (code.co_filename, frame.f_lineno, name, callers)
    site = sites.get(key)
    if site is None:
        if apps is None:
            apps = _caller_frames(back, _stack_depth)
        if len(sites) >= _MAX_SITES:
            sites.clear()
        site = sites[key] = CallSite(
            filename=code.co_filename,
            lineno=frame.f_lineno,
            function=outer.f_code.co_name,
            callers=tuple(_frame_site(app) for app in apps),
        )
    return site


def _caller_frames(frame: FrameType | None, depth: int) -> list[FrameType]:
    """``list(islice(_app_frames(frame), depth))``, walked inline: it runs for
    every statement (_site)."""
    found: list[FrameType] = []
    if depth <= 0:
        return found
    kinds = _kinds
    while frame is not None:
        code = frame.f_code
        try:
            kind = kinds[code.co_filename]
        except KeyError:
            kind = _kind(code.co_filename)
        kind &= ~_SPECIAL
        if kind == _HOOK:
            break
        if kind == _APP and not _is_session_method(frame):
            if code.co_name in _INLINED:
                frame = _outer(frame)
            found.append(frame)
            if len(found) == depth:
                break
        frame = frame.f_back
    return found


# A request that reaches the database with no line of the project between
# the framework's call of the view and the statement (a DRF generic view and
# its ModelSerializer, a TemplateResponse rendered after the view returned):
# the first application frame on the stack is then a middleware's
# ``get_response(request)`` line, or the line of the test that made the
# request. The call site is the view instead (see register_frames).
# id(code) -> what the walks for the call site do at a frame of that code:
# _DISPATCH, a function that calls the view (Django's
# BaseHandler._get_response); _ENTRY, one that takes a request in
# (BaseHandler.get_response; the middlewares run between the two); _HANDOVER,
# one that runs a call handed over from other code in a thread of its own
# (asgiref's SyncToAsync.thread_handler). The frames beyond a _HANDOVER frame
# did not make the call (they are whatever that thread ran before: a sync
# middleware of an async request), so the call site is the line that awaited
# it (_handover_site), when it is known. _special_files are the files of
# those functions, see _SPECIAL.
_DISPATCH, _ENTRY, _HANDOVER = 1, 2, 3
_special: dict[int, tuple[CodeType, int]] = {}
_special_files: frozenset[str] = frozenset()
# The frame of a _DISPATCH function -> (file, first line, name) of the view
# it called, or None when that is not known.
_view_of: Callable[[FrameType], tuple[str, int, str] | None] | None = None
_handover_site: Callable[[], CallSite | None] | None = None
_handover_origin: Callable[[], Origin | None] | None = None
# (view, the line that made the request) -> CallSite, as _sites
_view_sites: dict[object, CallSite] = {}


def register_frames(
    dispatch: Iterable[CodeType],
    entries: Iterable[CodeType],
    view_of: Callable[[FrameType], tuple[str, int, str] | None],
    handovers: Iterable[CodeType],
    handover_site: Callable[[], CallSite | None],
    handover_origin: Callable[[], Origin | None],
) -> None:
    """Frames of a web framework that the walks for the call site treat apart.

    ``dispatch`` are the code objects of the functions that call a view,
    ``entries`` those of the functions that take a request in, and
    ``view_of`` gives the view a ``dispatch`` frame called: the view, not
    the middleware, is the call site of a statement no line of the project
    runs. Past a frame of ``handovers`` the call site is ``handover_site()``
    when it gives one (see _special), and ``handover_origin()`` is the first
    part of the origin (see _joined).
    """
    global _view_of, _handover_site, _handover_origin, _special_files
    _special.clear()
    for kind, codes in (
        (_DISPATCH, dispatch),
        (_ENTRY, entries),
        (_HANDOVER, handovers),
    ):
        _special.update((id(code), (code, kind)) for code in codes)
    _special_files = frozenset(code.co_filename for code, _ in _special.values())
    _view_of = view_of
    _handover_site = handover_site
    _handover_origin = handover_origin
    _kinds.clear()


def _special_kind(frame: FrameType) -> int:
    """_DISPATCH, _ENTRY, _HANDOVER for a frame of such a function, else 0."""
    found = _special.get(id(frame.f_code))
    return found[1] if found is not None else 0


def _site_at(
    frame: FrameType, dispatched: FrameType | None, handed: bool, sites: Sites
) -> CallSite:
    """The call site of the first application frame ``frame``: the line that
    awaited the call when the walk passed a _HANDOVER frame, the view when
    it passed a _DISPATCH frame, else the frame's own line."""
    if handed and _handover_site is not None:
        site = _handover_site()
        if site is not None:
            return site
    if dispatched is not None:
        return _view_site(dispatched, frame, sites)
    return _site(frame, sites)


def _outside_request(frame: FrameType | None) -> FrameType | None:
    """The first application frame outside the request ``frame`` is in.

    The application frames inside are middlewares; the first one outside is
    the line that made the request (a test's ``client.get()``). None when
    there is none before the hook call that ran the test (a live server's
    thread).
    """
    stop = _hook_caller()
    outside = False
    while frame is not None:
        code = frame.f_code
        if stop and os.path.normcase(code.co_filename).startswith(stop):
            return None
        if _special_kind(frame) == _ENTRY:
            outside = True
        elif (
            outside
            and not _is_internal(code.co_filename)
            and not _is_session_method(frame)
        ):
            return _outer(frame) if code.co_name in _INLINED else frame
        frame = frame.f_back
    return None


def _view_site(dispatched: FrameType, first: FrameType, sites: Sites) -> CallSite:
    """The call site of a statement that the view ``dispatched`` called ran
    with no line of the project between them: ``first`` is the first
    application frame outwards (a middleware, or the test).

    The view's own first line when the view is the project's code, with the
    line that made the request and its callers as its callers; else the
    line that made the request, else ``first``.
    """
    # the statements of one request do not look for its view again
    mark = _mark(dispatched)
    last = mark.view
    if last is not None and last[0] == _epoch and last[1] is sites:
        return last[2]
    view = _view_of(dispatched) if _view_of is not None else None
    outside = _outside_request(dispatched)
    kind = None if view is None else _kinds.get(view[0])
    if view is not None and kind is None:
        kind = _kind(view[0])
    site: CallSite | None
    if view is None or kind != _APP:
        site = _site(outside if outside is not None else first, sites)
    else:
        # the line that made the request is part of the key: two requests
        # to one view from two lines of a test name each its own line
        key = (view, None if outside is None else (outside.f_code, outside.f_lineno))
        site = _view_sites.get(key)
        if site is None:
            if len(_view_sites) >= _MAX_SITES:
                _view_sites.clear()
            site = _view_sites[key] = CallSite(
                filename=view[0],
                lineno=view[1],
                function=view[2],
                callers=_callers(outside, _stack_depth) if outside is not None else (),
            )
    mark.view = (_epoch, sites, site)
    return site


def _first_external(
    frame: FrameType | None, sites: Sites, skipped: list[FrameType] | None = None
) -> CallSite | None:
    """The first application frame from ``frame`` outwards, as a call site.

    A method of a Session subclass is passed over (see _is_session_method);
    the first one is appended to ``skipped``, the call site to use when no
    other application frame is found. The frames of a web framework that
    the walk passes on the way may give another call site (see _site_at).
    """
    internal = _internal
    special = _special
    dispatched: FrameType | None = None
    handed = False
    while frame is not None:
        filename = frame.f_code.co_filename
        try:
            skip = internal[filename]
        except KeyError:
            skip = internal[filename] = _classify(filename)
        if not skip:
            if not _is_session_method(frame):
                return _site_at(frame, dispatched, handed, sites)
            if skipped is not None and not skipped:
                skipped.append(frame)
        elif special:
            kind = _special_kind(frame)
            if kind == _DISPATCH and dispatched is None:
                dispatched = frame
            elif kind == _HANDOVER:
                handed = True
        frame = frame.f_back
    return None


# Session._flush holds the UOWTransaction of one flush in its local
# `flush_context`. It sits behind a generated "warned" wrapper, so the frame is
# found by function name and file. If a SQLAlchemy release renames either, no
# statement is tagged and the write-loop rule counts every statement, as before.
# (Session._flush's file, its name, its local) from _compat.py, which
# tests/test_compat.py checks; read on first use, not imported at the top:
# _compat imports SQLAlchemy, and find_flush only runs inside its listeners.
_flush_names: tuple[str | None, str, str] | None = None


def _session_file() -> str | None:
    global _flush_names
    if _flush_names is None:
        from . import _compat

        _flush_names = (
            _compat.SESSION_FILE,
            _compat.FLUSH_FUNCTION,
            _compat.FLUSH_CONTEXT,
        )
    return _flush_names[0]


_flush_numbers = itertools.count(1)
_MAX_FLUSH_DEPTH = 60


def find_flush() -> int | None:
    """The number of the ORM flush this statement runs in, or None.

    The statements of one flush share a number: a unit of work cannot make them
    fewer, so they are not a loop of the application's own writes.
    """
    session_file = _session_file()
    if session_file is None:
        return None
    assert _flush_names is not None
    _, flush_function, flush_context = _flush_names
    frame: FrameType | None = sys._getframe(1)
    for _ in range(_MAX_FLUSH_DEPTH):
        if frame is None:
            return None
        code = frame.f_code
        if code.co_name == flush_function and code.co_filename == session_file:
            context = frame.f_locals.get(flush_context)
            if context is None:
                return None
            number = getattr(context, "_queryguard_flush", None)
            if number is None:
                number = next(_flush_numbers)
                try:
                    context._queryguard_flush = number
                except AttributeError:
                    return None
            return int(number)
        frame = frame.f_back
    return None


def find_callsite(sites: Sites | None = None) -> CallSite | None:
    """First stack frame outside SQLAlchemy, pytest, stdlib, site-packages and us.

    Methods of a Session subclass are passed over too, unless no other frame
    is found: they are part of the session, not the line that ran the query.

    When the stack ends inside a greenlet (async sessions), the search goes on
    in the parent greenlets, where the awaiting user code lives. ``sites`` is
    the cache of call sites to use instead of the process-wide one.
    """
    if sites is None:
        sites = _sites
    skipped: list[FrameType] = []
    site = _first_external(sys._getframe(1), sites, skipped)
    if site is not None:
        return site
    for frame in _parent_greenlet_frames():
        site = _first_external(frame, sites, skipped)
        if site is not None:
            return site
    return _site(skipped[0], sites) if skipped else None


# The ASGI scope types of a server's application call: a request, or the
# startup and shutdown of the application (see find_loop_site).
_REQUESTS = frozenset({"http", "websocket"})
_LIFESPAN = "lifespan"
_ASYNC_CODE = (
    inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR | inspect.CO_ITERABLE_COROUTINE
)


def find_loop_site() -> LoopSite | None:
    """Where a statement that runs on the thread of a running event loop
    came from, or None when it blocks nothing that the loop serves.

    One walk from the caller outwards, through the parent greenlets (a sync
    engine inside ``AsyncSession.run_sync()``), up to the hook call that ran
    the test, it looks for an ASGI application call (a coroutine with a
    ``scope`` dict of type ``http``, ``websocket`` or ``lifespan``) and, up
    to that call, for the nearest ``async def`` of the application that is
    not test code. None for a statement of a lifespan (the application's
    startup or shutdown: it serves no request yet) and for one that runs in
    neither a request nor an ``async def`` of the application: an async test
    that calls a sync function of the application blocks only its own loop.
    See LoopSite for what is found. Unlike ``find_callsite`` nothing is
    cached: the callers are this run's.
    """
    kinds = _kinds
    depth = _stack_depth
    first: FrameType | None = None  # the first application frame
    callers: list[CallSite] = []  # the application frames after it
    coroutine: FrameType | None = None  # the application's, nearest
    library: FrameType | None = None  # a library's async function, nearest
    scope: dict[str, Any] | None = None  # of the ASGI request
    deciding = True  # before the frame of the ASGI application call
    frame: FrameType | None = sys._getframe(1)
    parents: Iterator[FrameType] | None = None
    while True:
        if frame is None:
            if parents is None:
                parents = _parent_greenlet_frames()
            frame = next(parents, None)
            if frame is None:
                break
        code = frame.f_code
        try:
            kind = kinds[code.co_filename]
        except KeyError:
            kind = _kind(code.co_filename)
        kind &= ~_SPECIAL
        if kind == _HOOK:
            break
        if kind == _APP and not _is_session_method(frame):
            outer = _outer(frame) if code.co_name in _INLINED else frame
            if first is None:
                first = outer
            elif len(callers) < depth:
                callers.append(_frame_site(outer))
            if (
                deciding
                and coroutine is None
                and code.co_flags & _ASYNC_CODE
                and not _in_test_code(code.co_filename, frame)
            ):
                coroutine = outer
        if deciding and kind != _INTERNAL and code.co_flags & _ASYNC_CODE:
            found = _asgi_scope(frame)
            if found is not None:
                if found["type"] == _LIFESPAN:
                    return None
                scope = found
                deciding = False
            elif library is None and kind in (_LIBRARY, _PACKAGE):
                library = frame
        if not deciding and len(callers) >= depth:
            break
        frame = frame.f_back
    if scope is None and coroutine is None:
        return None
    site = None if first is None else _frame_site(first, tuple(callers))
    if coroutine is not None:
        return LoopSite(site, _frame_site(coroutine))
    if site is not None:
        # a sync function of the application in the request (called by a
        # library, before routing or after the endpoint returned): the
        # endpoint and the library's function may have run none of it
        return LoopSite(site, None)
    endpoint = _endpoint_site(scope)
    if endpoint is not None:
        return LoopSite(site, endpoint, endpoint=True)
    return LoopSite(site, None if library is None else _frame_site(library))


def _frame_site(frame: FrameType, callers: tuple[CallSite, ...] = ()) -> CallSite:
    code = frame.f_code
    return CallSite(
        filename=code.co_filename,
        lineno=frame.f_lineno,
        function=code.co_name,
        callers=callers,
    )


def _asgi_scope(frame: FrameType) -> dict[str, Any] | None:
    """The ASGI scope of the application call ``frame`` runs (``async def
    __call__(self, scope, receive, send)``), else None."""
    code = frame.f_code
    if not (
        "scope" in code.co_varnames
        or "scope" in code.co_cellvars
        or "scope" in code.co_freevars
    ):
        return None
    try:
        scope = frame.f_locals.get("scope")
    except Exception:  # noqa: BLE001  # a plugin bug must never break the user suite
        return None
    if not isinstance(scope, dict):
        return None
    kind = scope.get("type")
    return scope if kind == _LIFESPAN or kind in _REQUESTS else None


def _endpoint_site(scope: dict[str, Any] | None) -> CallSite | None:
    """The endpoint that the router of a Starlette application (FastAPI's
    too) put in the request's scope, as a call site at its first line."""
    endpoint = None if scope is None else scope.get("endpoint")
    if endpoint is None:
        return None
    try:
        while isinstance(endpoint, functools.partial):
            endpoint = endpoint.func
        endpoint = inspect.unwrap(endpoint)
        code = getattr(getattr(endpoint, "__func__", endpoint), "__code__", None)
    except Exception:  # noqa: BLE001  # a plugin bug must never break the user suite
        return None
    if not isinstance(code, CodeType):
        return None
    return CallSite(
        filename=code.co_filename, lineno=code.co_firstlineno, function=code.co_name
    )


def trim_to_user_code(exc: BaseException) -> None:
    """End the traceback of ``exc`` at the last frame of application code.

    For the exception that queryguard_strict raises inside SQLAlchemy's lazy
    loader: the frames below the attribute access (SQLAlchemy, the plugin)
    say nothing about the N+1, so the report ends at the line that read the
    relationship. Nothing changes when no such frame is found.
    """
    last_user = None
    tb = exc.__traceback__
    while tb is not None:
        if not _is_internal(tb.tb_frame.f_code.co_filename):
            last_user = tb
        tb = tb.tb_next
    if last_user is not None and last_user.tb_next is not None:
        last_user.tb_next = None
