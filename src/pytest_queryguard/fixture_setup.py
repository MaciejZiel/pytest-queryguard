"""The setup of the project's fixtures, measured apart (queryguard_fixtures).

Each fixture has a collector of its own while its setup runs, so one
application call in each of five fixtures is no loop. What it recorded is
checked at the end of the first test that uses the fixture and can report it,
with the fixture's name: a failure raised in the setup itself would be an
error of the test, and hide what the test does.

``setup_method()``, ``setUpClass()`` and the like are fixtures of pytest's own
that call the project's method, and are checked under the method's name.
unittest calls ``setUp()`` inside the test, where the plugin leaves it out of
the test's measurement (unittest_setup.py): it is measured here instead.
"""

from __future__ import annotations

import inspect
from collections.abc import Generator
from dataclasses import dataclass
from typing import Any

import pytest

from . import blocks, callsite
from .collector import QueryCollector, pop, push, restore, suspend
from .errors import record_error
from .events import ColumnLoadEvent, RelationshipLoadEvent, StatementEvent

MODES = ("off", "warn", "fail")

# pytest's fixtures for the set-up methods, by the start of their name, with
# the methods each calls (Django's setUpClass() calls setUpTestData())
_METHODS = {
    "_xunit_setup_module_fixture_": ("setUpModule", "setup_module"),
    "_xunit_setup_function_fixture_": ("setup_function",),
    "_xunit_setup_class_fixture_": ("setup_class",),
    "_xunit_setup_method_fixture_": ("setup_method",),
    "_unittest_setup_method_fixture_": ("setup_method",),
    "_unittest_setUpClass_fixture_": ("setUpClass", "setUpTestData"),
}


@dataclass(slots=True, eq=False)
class Setup:
    """A fixture's finished setup that recorded something to check."""

    where: str  # as the report names it: "the setup of fixture 'x'", "setUp()"
    # the fixture, and those whose setup requested it with getfixturevalue();
    # none for a setUp(), which is of one test only
    fixtures: tuple[pytest.FixtureDef[Any], ...]
    collector: QueryCollector
    # the test it was reported at: a rerun of that test reports it again
    nodeid: str | None = None


class FixtureSetups:
    """Registered as a plugin only when the option is on."""

    def __init__(
        self,
        max_events: int | None,
        in_call: pytest.StashKey[bool],
        test_code: callsite.TestCode,
    ) -> None:
        self._max_events = max_events
        self._in_call = in_call  # true in the item's stash while its body runs
        self._test_code = test_code
        # the setups that run now, innermost last; no collector: not measured
        self._running: list[tuple[pytest.FixtureDef[Any], QueryCollector | None]] = []
        self._setups: list[Setup] = []

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(
        self, fixturedef: pytest.FixtureDef[Any], request: pytest.FixtureRequest
    ) -> Generator[None, Any, Any]:
        # requested in the test's body: the test's own measurement has it
        if request._pyfuncitem.stash.get(self._in_call, False):
            return (yield)
        collector: QueryCollector | None = None
        where = ""
        methods: tuple[str, ...] = ()
        # the setup that requested this one with getfixturevalue() waits
        outer = self._running[-1][1] if self._running else None
        index = None if outer is None else suspend(outer)
        try:
            where = f"the setup of fixture {fixturedef.argname!r}"
            methods = _methods(fixturedef)
            if methods:
                name, ours = self._add_methods(request, methods)
                where = f"{name}()"
            else:
                ours = self._add_file(_source(fixturedef.func))
            if ours:
                collector = QueryCollector()
                collector.max_events = self._max_events
                push(collector)
        except Exception as exc:  # noqa: BLE001  # a plugin bug must never break the user suite
            record_error(exc, "start of a fixture's measurement")
            collector = None
        self._running.append((fixturedef, collector))
        recording = blocks.record_entered(collector)
        try:
            result = yield
        finally:
            blocks.stop_recording(recording)
            self._running.pop()
            if collector is not None:
                pop(collector)
            if outer is not None and index is not None:
                restore(outer, index)
        # not reached when the setup raised: its error is reported alone
        if collector is not None and methods:
            _leave_out_libraries(collector)
        if collector is not None and collector.statement_count:
            users = (fixturedef, *(running for running, _ in self._running))
            self._setups.append(Setup(where, users, collector))
        return result

    def _add_file(self, filename: str | None) -> bool:
        """Whether the file is the project's; its loops are then test code."""
        if filename is None or not callsite.of_the_project(filename):
            return False
        self._test_code.add_fixture_file(filename)
        return True

    def _add_methods(
        self, request: pytest.FixtureRequest, names: tuple[str, ...]
    ) -> tuple[str, bool]:
        """The set-up method that runs, and whether the project has a part in
        it: one that is only inherited from an installed package is not
        checked, as that package's fixtures are not."""
        # request.cls raises in a fixture of module scope
        cls = None if request.scope == "module" else request.cls
        holder: Any = request.module if cls is None else cls
        ours = self._add_files(getattr(holder, "__mro__", (holder,)), names)
        return next((name for name in names if hasattr(holder, name)), names[0]), ours

    def _add_files(self, owners: tuple[Any, ...], names: tuple[str, ...]) -> bool:
        """Whether a method that these classes (or the module) define is the
        project's. The files of all of them are test code: a base class may be
        in a plain module."""
        found = [
            self._add_file(_source(vars(owner).get(name)))
            for owner in owners
            for name in names
        ]
        return any(found)

    def begin_unittest(self, test: Any, name: str) -> QueryCollector | None:
        """Measure the ``setUp()`` of a unittest test, until end_unittest();
        None when no class of the project's defines one."""
        if not self._add_files(type(test).__mro__, (name,)):
            return None
        collector = QueryCollector()
        collector.max_events = self._max_events
        push(collector)
        return collector

    def end_unittest(
        self, item: pytest.Item, name: str, collector: QueryCollector, *, done: bool
    ) -> None:
        """``done``: the method returned. One that raised or skipped the test
        is reported by its own outcome alone, as a fixture's setup is."""
        pop(collector)
        _leave_out_libraries(collector)
        where = f"{name}()"
        # what an earlier test, or an earlier run of this one, left
        self._setups = [
            setup
            for setup in self._setups
            if setup.fixtures or (setup.nodeid == item.nodeid and setup.where != where)
        ]
        if done and collector.statement_count:
            self._setups.append(Setup(where, (), collector, item.nodeid))

    def of(self, item: pytest.Item) -> list[Setup]:
        """The setups to report at this test: of fixtures it uses, not
        reported yet (or at this same test, which runs again)."""
        if not self._setups:
            return []
        used = _fixtures_of(item)
        return [
            setup
            for setup in self._setups
            if setup.nodeid in (None, item.nodeid)
            and (
                not setup.fixtures
                or any(id(fixture) in used for fixture in setup.fixtures)
            )
        ]

    def reported(self, setup: Setup, item: pytest.Item, *, clean: bool) -> None:
        if clean:  # nothing to say at a rerun either: let its events go
            self._setups.remove(setup)
        else:
            setup.nodeid = item.nodeid

    @pytest.hookimpl
    def pytest_fixture_post_finalizer(self, fixturedef: pytest.FixtureDef[Any]) -> None:
        self._setups = [
            s for s in self._setups if not s.fixtures or s.fixtures[0] is not fixturedef
        ]


def _leave_out_libraries(collector: QueryCollector) -> None:
    """Drop what no line of the project ran: Django's own ``setUpClass()``
    loads the ``fixtures`` of a TestCase with a few statements per object."""

    def ours(event: StatementEvent | RelationshipLoadEvent | ColumnLoadEvent) -> bool:
        return event.path is not None or event.callsite is not None

    statements = [event for event in collector.statements if ours(event)]
    collector.statement_count -= len(collector.statements) - len(statements)
    collector.statements = statements
    relations = [event for event in collector.relationship_loads if ours(event)]
    dropped = len(collector.relationship_loads) - len(relations)
    collector.relationship_load_count -= dropped
    collector.relationship_loads = relations
    columns = [event for event in collector.column_loads if ours(event)]
    collector.column_load_count -= len(collector.column_loads) - len(columns)
    collector.column_loads = columns


def _fixtures_of(item: pytest.Item) -> set[int]:
    """The ids of the fixtures the test uses, also through other fixtures."""
    used: set[int] = set()
    info = getattr(item, "_fixtureinfo", None)
    if info is not None:
        for fixturedefs in info.name2fixturedefs.values():
            used.update(map(id, fixturedefs))
    # and those requested by name while it ran
    request = getattr(item, "_request", None)
    used.update(map(id, getattr(request, "_fixture_defs", {}).values()))
    return used


def _methods(fixturedef: pytest.FixtureDef[Any]) -> tuple[str, ...]:
    """The set-up methods that a fixture of pytest's own calls."""
    for start, names in _METHODS.items():
        if fixturedef.argname.startswith(start):
            return names
    return ()


def _source(function: Any) -> str | None:
    """The file of a function or method; None for a callable without one."""
    function = getattr(function, "__func__", function)  # a classmethod
    code = getattr(inspect.unwrap(function), "__code__", None)
    return None if code is None else code.co_filename
