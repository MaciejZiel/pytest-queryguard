from __future__ import annotations

import functools
import itertools
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeGuard, TypeVar

from .blocks import IgnoreBlock, Sieve, covering
from .collector import QueryCollector, boundary
from .events import (
    CAUSE_DEFERRED,
    CAUSE_EXPIRED,
    CAUSE_UNLOADED,
    ORM_SQLALCHEMY,
    CallSite,
    ColumnLoadEvent,
    RelationshipLoadEvent,
    StatementEvent,
    query_line,
    read_key,
)
from .findings import (
    KIND_COLUMN_LOAD,
    KIND_RELATIONSHIP,
    KIND_REPEAT,
    KIND_WRITE_LOOP,
)
from .sqltext import (
    MINUS_SIGN,
    PARAMETER,
    TYPE_NAME,
    is_schema_change,
    is_transaction_control,
    strip_quoted,
    write_verb,
)

_QUOTE = r"'(?:[^']|'')*'"
_STRING = re.compile(_QUOTE)
_NUMBER = re.compile(
    rf"(?:{MINUS_SIGN})?(?<![\w.])\d+(?:\.\d+)?(?![\w.])", re.IGNORECASE
)
_VALUE = rf"(?:{PARAMETER}|-?\d+(?:\.\d+)?|{_QUOTE})"
# A type name as drivers render it: INTEGER, DOUBLE PRECISION, VARCHAR(20)[],
# TIMESTAMP(3) WITH TIME ZONE, public.mood, "Sales"."Mood".
_WORD = r"\s+[A-Za-z_]\w*"
_TYPE = (
    rf"{TYPE_NAME}(?:\s*\.\s*{TYPE_NAME})*(?:{_WORD})*"
    rf"(?:\s*\(\s*\d+(?:\s*,\s*\d+)*\s*\)(?:{_WORD})*)?"
    r"(?:\s*\[\s*\d*\s*\])*"
)
# PostgreSQL drivers may cast each bound value: $1::INTEGER or CAST(? AS INTEGER).
_ITEM = (
    rf"(?:CAST\s*\(\s*{_VALUE}\s+AS\s+{_TYPE}\s*\)"
    rf"|{_VALUE}(?:\s*::\s*{_TYPE})?)"
)
# A row of values, for a list of tuples: (a, b) IN ((?, ?), (?, ?)), which
# SQLite wants as IN (VALUES (?, ?), (?, ?)).
_ROW = rf"\(\s*{_ITEM}(?:\s*,\s*{_ITEM})*\s*\)"
_IN_LIST = re.compile(
    rf"\bIN\s*(?:{_ROW}"
    rf"|\(\s*(?:VALUES\s*)?(?P<rows>{_ROW}(?:\s*,\s*{_ROW})*)\s*\))",
    re.IGNORECASE,
)
_IN_ROWS = re.compile(_ROW, re.IGNORECASE)
_DOLLAR_PARAM = re.compile(r"\$\d+")
_WS = re.compile(r"\s+")
# Pagination: OFFSET, or LIMIT with a range comparison on a parameter (keyset).
# MySQL and MariaDB write the offset first, before a comma: LIMIT 20, 10 (and
# SQLAlchemy renders .offset() so there, also without .limit()).
# A LIMIT or OFFSET value: a bound parameter of any paramstyle, or a number.
_PAGE_VALUE = rf"(?:{PARAMETER}|\d+)"
_OFFSET = re.compile(rf"\bOFFSET\b|\bLIMIT\s+{_PAGE_VALUE}\s*,", re.IGNORECASE)
_LIMIT = re.compile(r"\bLIMIT\b|\bFETCH\s+(?:FIRST|NEXT)\b|\bTOP\b", re.IGNORECASE)
_RANGE = re.compile(rf"[<>]=?\s*{PARAMETER}")
# A bound parameter in the statement text, and what names its value: the
# position for ? and %s, the name for %(name)s and :name, the number for $1.
# String literals and quoted names come first so that what is inside them is
# skipped.
_BIND = re.compile(
    rf"{_QUOTE}"
    r'|"(?:[^"]|"")*"'
    r"|(?P<pos>\?|%s)|%\((?P<name>\w+)\)s"
    r"|(?<![:\w]):(?P<colon>[A-Za-z_]\w*)|\$(?P<num>\d+)"
)
# What the text just before a parameter says it is (searched on a short tail).
_CAST_OPEN = r"(?:CAST\s*\(\s*)?"
_BEFORE_OFFSET = re.compile(rf"\bOFFSET\s*{_CAST_OPEN}$", re.IGNORECASE)
_BEFORE_LIMIT = re.compile(
    rf"(?:\bLIMIT|\bFETCH\s+(?:FIRST|NEXT)|\bTOP)\s*\(?\s*{_CAST_OPEN}$",
    re.IGNORECASE,
)
# <, <=, >, >= but not <> (not equal).
_BEFORE_RANGE = re.compile(rf"(?<![<>!=])(?:<=?|>=?)\s*{_CAST_OPEN}$")
# The count after MySQL's LIMIT <offset>, (the offset is before the comma).
_BEFORE_LIMIT_COUNT = re.compile(
    rf"\bLIMIT\s+{_PAGE_VALUE}\s*,\s*{_CAST_OPEN}$", re.IGNORECASE
)
_BEFORE_LIMIT_ONLY = re.compile(r"\bLIMIT\s*$", re.IGNORECASE)
_COMMA_NEXT = re.compile(r"\s*,")
# PostgreSQL's list in one array parameter: id = ANY(%s), ANY (CAST($1 AS ...)).
# Only a plain column, and never in a statement with a NOT (_layout).
_ANY_ARRAY = re.compile(
    rf"""\b(?:WHERE|AND|OR|ON)\b[\s(]*[\w."]+\s*=\s*ANY\s*\(\s*{_CAST_OPEN}""",
    re.IGNORECASE,
)
_NOT = re.compile(r"\bNOT\b", re.IGNORECASE)
# LIMIT 4 OFFSET 8 rendered with literal values, and MySQL's LIMIT 8, 4.
_PAGE_LITERAL = re.compile(
    r"\b(LIMIT|OFFSET)\s+(\d+)\b(?:\s*,\s*(\d+)\b)?", re.IGNORECASE
)
# A chunk is a slice of a longer list: at least this many values per IN list.
# Shorter lists usually come from one item's own rows (an order's two
# addresses, a customer's ten orders), which is a loop, not batching. Batch
# sizes in loaders and ORMs are larger (SQLAlchemy's selectinload uses 500).
MIN_CHUNK = 50
# Distinct instances that must load columns on their own to count as N+1: as
# high as the repeat rule, because touching a few objects after a commit is
# ordinary test code.
DEFAULT_COLUMN_LOAD_THRESHOLD = 5
_T = TypeVar("_T")
_E = TypeVar("_E", RelationshipLoadEvent, ColumnLoadEvent, StatementEvent)

# How the count rules group what they count: one group per test, or one per
# Session (or connection checkout). See docs/how-detection-works.md.
SCOPE_TEST = "test"
SCOPE_SESSION = "session"
SCOPES = (SCOPE_TEST, SCOPE_SESSION)


def collapse_lists(sql: str) -> str:
    """Collapse whitespace and parameter lists, so IN lists of any length match."""
    return _IN_LIST.sub("IN (...)", _WS.sub(" ", sql).strip())


@functools.lru_cache(maxsize=2048)
def normalize(sql: str) -> str:
    """Reduce a statement to a shape shared by all its executions.

    Pure, and a suite repeats the same statement texts, so the last 2048 are
    remembered.
    """
    # Lists first, so every placeholder style collapses to the same text.
    out = collapse_lists(sql)
    out = _STRING.sub("?", out)
    # Numbered parameters ($1, $2) become "?" so they compare equal.
    out = _DOLLAR_PARAM.sub("?", out)
    return _NUMBER.sub("?", out)


@dataclass(frozen=True, slots=True)
class RelationshipFinding:
    relationship: str
    count: int
    first: CallSite | None
    sample_sql: str | None
    scalar: bool = False  # many-to-one or one-to-one: joinedload, not selectinload
    # With scope "test": how many Sessions the loads came from. With scope
    # "session" it stays 1 and ``scoped`` is set: the count is for one Session.
    scopes: int = 1
    scoped: bool = False
    # Where the parents were loaded, when every load knows it: the first site,
    # and how many other sites there were.
    parent_site: CallSite | None = None
    other_parent_sites: int = 0
    # The query class and relationship chain that load the parents, when every
    # load has the same one (see events.ParentLoad); None when unknown.
    parent_root: str | None = None
    parent_path: tuple[tuple[str, bool], ...] = ()
    # The ORM that recorded the loads (events.ORM_*): the wording of the fix.
    orm: str = ORM_SQLALCHEMY
    # Test code drives the repetition (see _driven): it belongs with the test
    # code's findings (queryguard_test_code).
    driven: bool = False
    # A parent was itself loaded through this relationship, which therefore leads
    # to its own model: a walk through a tree, more than one level.
    nested: bool = False
    query_name: str | None = None  # RelationshipLoadEvent.query_name
    parent_base: str | None = None  # ParentLoad.base, when every load has the same


@dataclass(frozen=True, slots=True)
class RepeatFinding:
    sql: str
    count: int
    first: CallSite | None
    # Found by the small-repeat rule: a few runs from one line, each with
    # different parameters, below the repeat threshold.
    varying: bool = False
    # See RelationshipFinding: Sessions or connection checkouts counted over.
    scopes: int = 1
    scoped: bool = False
    orm: str = ORM_SQLALCHEMY
    driven: bool = False  # see RelationshipFinding
    # Django: the relation every run was built from (StatementEvent.through),
    # a filtered or chained queryset of a related manager; None otherwise.
    through: str | None = None
    # (query class, lookup) for its Prefetch (StatementEvent.through_lookup)
    through_lookup: tuple[str, str] | None = None
    # Every run had the same text and parameters, and no function or clock that
    # answers anew: nothing to fetch with IN (...).
    same: bool = False
    constant: bool = False  # the same text and parameters, whatever they call
    # Where the runs differ (_changing), for the text of the fix alone: never a
    # value, and no part of what identifies the finding.
    changing: tuple[str, ...] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class WriteLoopFinding:
    """One shape of write (an INSERT, an UPDATE, ...) run row by row from one line."""

    sql: str
    verb: str  # see sqltext.write_verb
    count: int
    first: CallSite | None
    scopes: int = 1
    scoped: bool = False
    orm: str = ORM_SQLALCHEMY
    driven: bool = False  # see RelationshipFinding


@dataclass(frozen=True, slots=True)
class ColumnLoadFinding:
    """Instances of one class that each loaded columns in their own statement."""

    owner: str  # the mapped class
    attributes: tuple[str, ...]  # what was loaded (deferred columns only)
    cause: str  # events.CAUSE_*
    count: int  # loads
    instances: int  # distinct instances
    first: CallSite | None
    sample_sql: str | None
    scopes: int = 1
    scoped: bool = False
    base: str | None = None  # the class the query selected, for CAUSE_POLYMORPHIC
    single_table: bool = False  # CAUSE_POLYMORPHIC: the columns are in its table
    orm: str = ORM_SQLALCHEMY
    driven: bool = False  # see RelationshipFinding
    # What every session.refresh(obj, [names]) named (ColumnLoadEvent)
    relationships: tuple[tuple[str, bool], ...] = ()
    primary_key: str | None = None  # ColumnLoadEvent.primary_key

    @property
    def label(self) -> str:
        return _column_label(self.owner, self.attributes, self.cause)


def _column_label(owner: str, attributes: tuple[str, ...], cause: str) -> str:
    """``Book.summary`` (deferred columns) or ``Book (expired)``: a column-load label."""
    if cause == CAUSE_DEFERRED and attributes:
        return f"{owner}.{','.join(attributes)}"
    return f"{owner} ({cause})"


Detection = RelationshipFinding | RepeatFinding | ColumnLoadFinding | WriteLoopFinding
# The name this union had before findings.Finding existed.
Finding = Detection


@dataclass(frozen=True, slots=True)
class _Units:
    """How a count rule splits the events of a test before it counts them.

    ``scope`` maps an event's scope to its unit (QueryCollector.unit_of, or
    the scope itself with scope "session"). ``paths`` splits by call path as
    well (see ``_split``).
    """

    scope: Callable[[int | None], object]
    paths: bool


def _split(items: Sequence[_E], units: _Units) -> list[list[_E]]:
    """One group per unit, in order of first use.

    With ``units.paths``, an event whose call path no other event of
    ``items`` has is a unit of its own: code that runs the same statement at
    separate lines (a helper called five times in a row, a test that sends
    five requests one after the other) runs it once per path, and is no loop.
    The events whose path repeats are the passes of a loop and count
    together, whatever path each has, so that a loop whose passes take two
    paths is not split in two. So do the events whose path parts from
    another one at a call of another function (``_dispatched``): a loop
    whose passes each call a method of their own. An event without a path
    counts with them.

    The path of a statement is its whole call path (``StatementEvent.path``).
    The path of a lazy load or a column load is only the test lines that
    called the application (``RelationshipLoadEvent.entry``): a loop over
    objects already in the Session runs a load for some of them only, so
    one load at a line of the application can still be a pass of a loop;
    two calls of the application from separate lines of the test are not.
    """
    repeated = _repeated_paths(items) if units.paths else None
    groups: dict[object, list[_E]] = {}
    for item in items:
        path = None
        if repeated is not None:
            path = _path_of(item)
            if path in repeated:
                path = None
        groups.setdefault((units.scope(item.scope), path), []).append(item)
    return list(groups.values())


def _path_of(item: object) -> object:
    """The path ``_split`` tells ``item`` apart by: see there."""
    if isinstance(item, StatementEvent):
        return item.path
    return getattr(item, "entry", None)


def _repeated_paths(items: Sequence[Any]) -> set[object]:
    """The call paths of the passes of a loop: those that more than one of
    ``items`` has, and those that part from another at a call of another
    function (``_dispatched``)."""
    seen: set[object] = set()
    repeated: set[object] = set()
    for item in items:
        path = _path_of(item)
        if path is None:
            continue
        if path in seen:
            repeated.add(path)
        else:
            seen.add(path)
    if len(seen) > 1 and len(seen) > len(repeated):  # a path of its own
        repeated |= _dispatched(seen)
    return repeated


def _dispatched(paths: set[Any]) -> set[Any]:
    """The paths that part from another one at a call of another function.

    A path is ``callsite.Entry``: per frame, innermost first, its file, line,
    the first line of its function and whether it called the next frame
    through other code; the paths of one test end in the same frames (the
    test function). Two paths that share their outer frames down to a line
    that called, directly, two different functions (a method chosen by the
    type of each item, a handler looked up in a dict) are passes of one loop
    over those items. Two that go on at different lines of one function are
    calls on separate lines, and so are two that a framework called from one
    line of the test (a request hook and the view of one request): the
    frames of the framework lie between. Not for more than ``_MAX_DISPATCH``
    paths, where the pairing would cost more than it is worth.
    """
    if len(paths) > _MAX_DISPATCH:
        return set()
    # the outer frames shared -> the function each path goes on in -> paths
    below: dict[tuple[Any, ...], dict[object, list[Any]]] = {}
    for path in paths:
        depth = len(path)
        for shared in range(1, depth):
            outer = path[depth - shared :]
            if outer[0][3]:
                continue  # called the next one through other code
            inner = path[depth - shared - 1]
            function = (inner[0], inner[2])
            below.setdefault(outer, {}).setdefault(function, []).append(path)
    found: set[Any] = set()
    for functions in below.values():
        if len(functions) > 1:
            for group in functions.values():
                found.update(group)
    return found


_MAX_DISPATCH = 256


def _units(collector: QueryCollector, scoped: bool, paths: bool = True) -> _Units:
    """What a count rule counts together: see _split.

    With scope "session", each scope. With "test", the scopes begun from
    lines of their own and the requests of Django's test client one by one,
    and all others together (QueryCollector.unit_of). With either, the events
    of a call path of their own one by one. When events were left out
    (``max_events``) the stored ones are not all there is: only scope
    "session" splits them by scope, and scope "test" by request only
    (``collector.boundary``), without the call paths. ``paths`` False keeps
    the call paths together.
    """
    truncated = collector.truncated
    paths = paths and not truncated
    if scoped:
        return _Units(lambda scope: scope, paths)
    if truncated:
        return _Units(boundary, False)
    return _Units(collector.unit_of if collector.counts_units() else boundary, paths)


def _side(items: Sequence[_T], test_code: bool | None) -> Sequence[_T]:
    """The events a count rule looks at: all of them (None), the application's
    (False) or those of the test code (True), see StatementEvent.test_code."""
    if test_code is None:
        return items
    return [item for item in items if getattr(item, "test_code", False) is test_code]


def _scope_count(items: Sequence[_E], scoped: bool) -> int:
    """See RelationshipFinding.scopes."""
    return 1 if scoped else len({item.scope for item in items})


def _shared(values: Iterable[_T]) -> _T | None:
    """The value all of them are, else None."""
    found = set(values)
    return found.pop() if len(found) == 1 else None


def _driven(items: Sequence[Any], key: Callable[[Any], object] = id) -> bool:
    """Whether test code drives the repetition of ``items``.

    It does when each of them ran in a call that test code made into the
    application (``StatementEvent.call``: a pass of a loop in the test, a
    fixture or a factory making its objects one by one, a test helper called
    per case), more than one call took part, and no call ran them in a loop
    of its own: within one call, each line of the application (the event's
    ``path``) ran one of them (distinct by ``key``). The application does a fixed
    amount of work per call, once or once on each of a few lines (a release
    that reads the talks of the new schedule and of the previous one), as it
    does in production for each request or job. A call that ran two at one
    line is a loop (or a repetition) of the application itself, however
    short, and keeps the finding the application's; so does a call whose
    lines part at a call of another function, a method per item
    (``_dispatched``).
    """
    calls: dict[int, dict[object, object]] = {}
    for item in items:
        call = item.call
        if call is None:
            return False
        lines = calls.setdefault(call, {})
        value = key(item)
        if lines.setdefault(item.path, value) != value:
            return False
    if len(calls) < 2:
        return False
    for lines in calls.values():
        if len(lines) > 1 and _dispatched({p for p in lines if p is not None}):
            return False
    return True


def _hidden(
    sieve: Sieve | None,
    events: Sequence[Any],
    kind: str,
    label: str,
    held: list[IgnoreBlock],
) -> bool:
    """True when ``events`` all ran inside ignore() blocks for ``kind`` and ``label``.

    The blocks go to ``held``; they count as used (``_note_hidden``) only
    when no other group of the same finding is reported instead.
    """
    if sieve is None:
        return False
    blocks = covering(events, kind, label)
    held.extend(blocks)
    return bool(blocks)


def _note_hidden(sieve: Sieve | None, held: list[IgnoreBlock]) -> None:
    if sieve is not None:
        sieve.note(held)


def _largest(
    groups: Iterable[tuple[list[_E], int]],
    kind: str,
    label: str,
    sieve: Sieve | None,
    drive: bool,
    key: Callable[[Any], object] = id,
) -> tuple[list[_E] | None, int, bool, list[IgnoreBlock]]:
    """The group with the highest count, that count, and whether test code
    drives it (``_driven`` by ``key``): one that it does not comes first.

    Without the groups inside ignore() blocks. The blocks count as used when
    that leaves no group (None), and come last.
    """
    best: dict[bool, tuple[list[_E], int]] = {}
    held: list[IgnoreBlock] = []
    for events, count in groups:
        driven = drive and _driven(events, key)
        if driven in best and count <= best[driven][1]:
            continue
        if not _hidden(sieve, events, kind, label, held):
            best[driven] = events, count
    if not best:
        _note_hidden(sieve, held)
        return None, 0, False, held
    by_test_code = False not in best
    events, count = best[by_test_code]
    return events, count, by_test_code, held


def _parents(
    loads: Sequence[RelationshipLoadEvent],
) -> tuple[CallSite | None, int, str | None, tuple[tuple[str, bool], ...]]:
    """(parent site, other sites, root, path) for a finding; see RelationshipFinding.

    A site or a path is given only when every load knows one: a load whose
    parent was created in the test, not loaded, could come from anywhere.
    """
    parents = [load.parent for load in loads]
    sites: dict[CallSite, None] = {}
    for parent in parents:
        if parent is None or parent.callsite is None:
            sites.clear()
            break
        sites[parent.callsite] = None
    first = next(iter(sites), None)
    root: str | None = None
    path: tuple[tuple[str, bool], ...] = ()
    known = parents[0]
    if known is not None and known.root is not None:
        way = (known.root, known.path)
        if all(p is not None and (p.root, p.path) == way for p in parents):
            root, path = way
    return first, max(len(sites) - 1, 0), root, path


def _n_plus_one_groups(
    loads: Sequence[RelationshipLoadEvent], threshold: int
) -> list[list[RelationshipLoadEvent]]:
    """The groups of loads of one relationship that make an N+1.

    As in strict mode, the parents are grouped by the query line that loaded
    them, and a group needs ``threshold`` distinct parents, so two
    single-object lookups at two lines are no N+1 (#307), nor are two at one
    line whose objects are read through two call paths (``query_line``,
    Django: a lookup helper called from two lines). A parent whose
    query is unknown (made by the test, loaded before the measurement, read
    by two queries) is grouped by the line that read the relationship
    instead: a loop reads it at one line, straight-line code that reads the
    relationship of a few objects one by one at lines of their own. Its loads
    also count for every query line whose parents were read at the same line,
    so an unknown origin never hides a loop; a load read where no line of the
    application is known counts for every group.
    """
    unknown: dict[object, list[RelationshipLoadEvent]] = {}
    groups: dict[object, list[RelationshipLoadEvent]] = {}
    for load in loads:
        line = query_line(load)
        if line is None:
            unknown.setdefault(read_key(load), []).append(load)
        else:
            groups.setdefault(line, []).append(load)
    # read at an unknown line (no frame of the application): may be any line
    anywhere = unknown.pop(None, [])
    # every load of an unknown parent read at a line, whatever its call path
    at_line: dict[CallSite | None, list[RelationshipLoadEvent]] = {}
    for group in unknown.values():
        at_line.setdefault(group[0].callsite, []).extend(group)
    candidates = []
    for group in groups.values():
        lines = dict.fromkeys(load.callsite for load in group)
        candidates.append(
            [
                *group,
                *(load for line in lines for load in at_line.get(line, ())),
                *anywhere,
            ]
        )
    candidates.extend([*group, *anywhere] for group in unknown.values())
    if anywhere:
        candidates.append(anywhere)
    return [
        group
        for group in candidates
        if len({load.parent_key for load in group}) >= threshold
    ]


def _merge(
    loads: Sequence[RelationshipLoadEvent],
    groups: Sequence[Sequence[RelationshipLoadEvent]],
) -> list[RelationshipLoadEvent]:
    """The loads of ``groups``, once each, in the order of ``loads``."""
    if len(groups) == 1 and len(groups[0]) == len(loads):
        return list(loads)
    kept = {id(load) for group in groups for load in group}
    return [load for load in loads if id(load) in kept]


def _relationship_findings(
    collector: QueryCollector,
    threshold: int,
    scoped: bool = False,
    sieve: Sieve | None = None,
    test_code: bool | None = None,
    drive: bool = False,
) -> list[RelationshipFinding]:
    by_name: dict[str, list[RelationshipLoadEvent]] = {}
    for load in _side(collector.relationship_loads, test_code):
        if load.parent_key is not None:
            by_name.setdefault(load.relationship, []).append(load)
    # Strict mode raises at a lazy load, before the later ones show which
    # test lines call the application again: the lazy loads of every test
    # line count together there, and so they do here.
    units = _units(collector, scoped, paths=collector.strict is None)
    # nor does it know yet whether test code drives the repetition
    drive = drive and collector.strict is None
    found: list[RelationshipFinding] = []
    for name, loads in by_name.items():
        best: list[RelationshipLoadEvent] | None = None
        best_parents = 0
        best_dropped: list[IgnoreBlock] = []
        driven: tuple[list[RelationshipLoadEvent], int, list[IgnoreBlock]] | None = None
        held: list[IgnoreBlock] = []
        for scope_loads in _split(loads, units):
            groups = _n_plus_one_groups(scope_loads, threshold)
            if not groups:
                continue
            # a query line whose loads all ran inside ignore() blocks is
            # left out of the finding; the others are still reported
            dropped: list[IgnoreBlock] = []
            shown = [
                group
                for group in groups
                if not _hidden(sieve, group, KIND_RELATIONSHIP, name, dropped)
            ]
            if not shown:
                held.extend(dropped)
                continue
            group = _merge(scope_loads, shown)
            parents = len({load.parent_key for load in group})
            if drive and _driven(group, lambda load: load.parent_key):
                if driven is None or parents > driven[1]:
                    driven = (group, parents, dropped)
            elif parents > best_parents:
                best, best_parents, best_dropped = group, parents, dropped
        is_driven = best is None and driven is not None
        if is_driven:
            assert driven is not None
            best, best_parents, best_dropped = driven
        if best is None:
            _note_hidden(sieve, held)
            continue
        # the blocks that left a query line out of the reported finding
        _note_hidden(sieve, best_dropped)
        scope = best[0].scope
        # A lazy load is the statement the finding counts; the query of an
        # eager loader carries the same label and is used only when no lazy
        # load was recorded (events beyond the cap).
        sample = None
        best_rank = 0
        for stmt in collector.statements:
            if stmt.relationship != name:
                continue
            same = (
                stmt.scope == scope
                if scoped
                else boundary(stmt.scope) == boundary(scope)
            )
            rank = (2 if stmt.lazy_load else 1) * 2 + (1 if same else 0)
            if rank > best_rank:
                sample, best_rank = stmt.sql, rank
                if rank == 5:
                    break
        found.append(
            relationship_finding(
                best,
                len(best),
                next((load.callsite for load in best if load.callsite), None),
                sample,
                scopes=_scope_count(best, scoped),
                scoped=scoped,
                driven=is_driven,
            )
        )
    return sorted(found, key=lambda f: -f.count)


def relationship_finding(
    loads: Sequence[RelationshipLoadEvent],
    count: int,
    first: CallSite | None,
    sample_sql: str | None = None,
    *,
    scopes: int = 1,
    scoped: bool = False,
    driven: bool = False,
) -> RelationshipFinding:
    """The finding of ``loads`` of one relationship; strict mode has only the last."""
    last = loads[-1]
    site, others, root, path = _parents(loads)
    return RelationshipFinding(
        last.relationship,
        count,
        first,
        sample_sql,
        scalar=last.scalar,
        scopes=scopes,
        scoped=scoped,
        parent_site=site,
        other_parent_sites=others,
        parent_root=root,
        parent_path=path,
        orm=last.orm,
        driven=driven,
        nested=any(
            load.parent is not None
            and load.parent.path
            and load.parent.path[-1][0] == last.relationship
            for load in loads
        ),
        query_name=last.query_name,
        parent_base=_shared(
            load.parent.base if load.parent else None for load in loads
        ),
    )


def _column_load_findings(
    collector: QueryCollector,
    threshold: int,
    scoped: bool = False,
    sieve: Sieve | None = None,
    test_code: bool | None = None,
    drive: bool = False,
) -> list[ColumnLoadFinding]:
    groups: dict[
        tuple[str, tuple[str, ...], str, str | None, bool], list[ColumnLoadEvent]
    ] = {}
    for load in _side(collector.column_loads, test_code):
        if load.cause != CAUSE_DEFERRED:
            attrs: tuple[str, ...] = ()
        else:
            attrs = load.attributes
        # whole instances and some columns expired count together; the
        # finding is "expired" only when every load was a whole instance
        cause = CAUSE_EXPIRED if load.cause == CAUSE_UNLOADED else load.cause
        # subclass columns left out by queries of two base classes need the
        # option on each query: one finding per queried class
        key = (load.owner, attrs, cause, load.base, load.single_table)
        groups.setdefault(key, []).append(load)
    units = _units(collector, scoped)
    found: list[ColumnLoadFinding] = []
    for (owner, attrs, cause, base, single_table), all_loads in groups.items():
        if cause == CAUSE_EXPIRED and any(
            load.cause == CAUSE_UNLOADED for load in all_loads
        ):
            cause = CAUSE_UNLOADED
        label = _column_label(owner, attrs, cause)
        loops = (
            (loads, keys)
            for loads in _split(all_loads, units)
            if (keys := len({load.instance_key for load in loads})) >= threshold
        )
        best, instances, driven, _ = _largest(
            loops,
            KIND_COLUMN_LOAD,
            label,
            sieve,
            drive,
            lambda load: load.instance_key,
        )
        if best is None:
            continue
        site = next((load.callsite for load in best if load.callsite), None)
        sample = next((load.sql for load in best if load.sql), None)
        found.append(
            ColumnLoadFinding(
                owner,
                attrs,
                cause,
                len(best),
                instances,
                site,
                sample,
                _scope_count(best, scoped),
                scoped,
                base,
                single_table,
                best[0].orm,
                driven,
                _shared(load.relationships for load in best) or (),
                # classes of one name may have other keys
                _shared(load.primary_key for load in best),
            )
        )
    return sorted(found, key=lambda f: -f.count)


# A VALUES list, and what is before it: "IN (" for a filter, "(" for a table made
# of values, "=" for MySQL's VALUES(column), nothing for the rows of an INSERT.
_VALUES_LIST = re.compile(
    r"(?P<before>\bIN\s*\(\s*|\(\s*|=\s*)?\bVALUES\s*(?=\()", re.IGNORECASE
)
_ROW_WORD = re.compile(r"\bROW\s*\(", re.IGNORECASE)  # MySQL's VALUES ROW(...), ...
_PYFORMAT = re.compile(r"%\(\w+\)s")
_HAS_BIND = re.compile(r"\?|%s|(?<!:):\w+|\$\d+")
# WHERE id = and a value; a string is a blank there (strip_quoted).
_ONE_KEY = re.compile(
    rf"\bWHERE\b.*?=(?:\s*(?:{PARAMETER}|-?\d)|\s+(?:AND\b|OR\b|RETURNING\b|;|$))",
    re.IGNORECASE | re.DOTALL,
)
_JOINS = {
    "UPDATE": re.compile(r"\b(?:FROM|JOIN)\b", re.IGNORECASE),
    "DELETE": re.compile(r"\b(?:USING|JOIN)\b", re.IGNORECASE),
}


@functools.lru_cache(maxsize=2048)
def _value_rows(sql: str) -> int:
    """The number of rows a statement writes from its VALUES (1 without one).

    The list of an INSERT, or a table made of values that the statement writes
    from (``INSERT INTO t SELECT ... FROM (VALUES ...)``, ``WITH v AS (VALUES
    ...) UPDATE t ... FROM v``). An UPDATE or DELETE of one key that has such a
    table for something else writes one row.
    """
    text = _PYFORMAT.sub("?", strip_quoted(sql))  # its parentheses are no group
    text = _ROW_WORD.sub("(", text)
    own: list[int] = []
    tables: list[int] = []  # where the list of each table of values starts
    for match in _VALUES_LIST.finditer(text):
        before = (match.group("before") or "").upper()
        if not before:
            own.append(_rows_from(text, match.end())[0])
        elif before[0] == "(":
            tables.append(match.end())
    if not tables:
        return max(own, default=1)
    verb = write_verb(sql)
    if own and verb != "MERGE":  # MERGE ... USING (VALUES ...) ... INSERT VALUES (...)
        return max(own)
    rows = 1
    joins = _JOINS.get(verb or "")
    top = "" if joins is None else _top_level(text)
    written_from = joins is None or joins.search(top) or not _ONE_KEY.search(top)
    for start in tables:
        count, end = _rows_from(text, start)
        if joins is None or (written_from and _HAS_BIND.search(text, start, end)):
            rows = max(rows, count)
    return rows


# The two statements in which Django writes several rows without VALUES:
# bulk_create() on PostgreSQL, whose parameters start with one array per column,
_BULK_CREATE = re.compile(
    r"\s*INSERT INTO \S+ \([^()]*\) SELECT \* FROM UNNEST\(", re.IGNORECASE
)
# and bulk_update(), a CASE branch per key of a WHERE that is only an IN list.
_BULK_UPDATE_KEYS = re.compile(r"""\bWHERE\s+([\w."`]+)\s+$""", re.IGNORECASE)


@functools.lru_cache(maxsize=2048)
def _is_bulk_update(sql: str) -> bool:
    if not sql.startswith("UPDATE "):
        return False
    lists = list(_IN_LIST.finditer(sql))
    if not lists or sql[lists[-1].end() :].strip():
        return False
    column = _BULK_UPDATE_KEYS.search(sql[: lists[-1].start()])
    keys = lists[-1][0].count(",") + 1
    return (
        column is not None and keys > 1 and sql.count(f"WHEN ({column[1]} = ") >= keys
    )


def _writes_several_rows(stmt: StatementEvent) -> bool:
    """Whether one statement carries the values of several rows: in its VALUES
    (_value_rows), or as Django's ``bulk_create()`` and ``bulk_update()`` write
    them. Any other statement counts as one row, so a loop over it is reported.
    """
    if _value_rows(stmt.sql) > 1 or _is_bulk_update(stmt.sql):
        return True
    values = stmt.parameters
    return (
        _BULK_CREATE.match(stmt.sql) is not None
        and isinstance(values, (list, tuple))
        and bool(values)
        and isinstance(values[0], (list, tuple))
        and len(values[0]) > 1
    )


def _rows_from(sql: str, start: int) -> tuple[int, int]:
    """The number of groups in parentheses, separated by commas, from
    ``start``, and where they end."""
    rows = depth = 0
    for i in range(start, len(sql)):
        ch = sql[i]
        if ch == "(":
            if depth == 0:
                rows += 1
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:  # the end of a table made of values
                return rows, i
        elif depth == 0 and ch != "," and not ch.isspace():
            return rows, i  # RETURNING, ON CONFLICT ...
    return rows, len(sql)


def _top_level(sql: str) -> str:
    """The text outside parentheses."""
    out, depth, start = [], 0, 0
    for match in re.finditer(r"[()]", sql):
        if match[0] == "(":
            if depth == 0:
                out.append(sql[start : match.start()])
            depth += 1
        else:
            depth = max(depth - 1, 0)
            start = match.end()
    if depth == 0:
        out.append(sql[start:])
    return " ".join(out)


def _write_loop_findings(
    collector: QueryCollector,
    threshold: int,
    scoped: bool = False,
    sieve: Sieve | None = None,
    test_code: bool | None = None,
    drive: bool = False,
) -> list[WriteLoopFinding]:
    """The same write, one row per statement, from one line.

    ``executemany`` and statements that carry several rows
    (_writes_several_rows) are already batched, so they are never counted, nor
    are the chunks of one list of keys (``DELETE ... WHERE id IN (...)``, see
    _partitions). The statements of one ORM flush count as one: SQLAlchemy
    sent them as it had to.
    """
    groups: dict[tuple[str, object], list[StatementEvent]] = {}
    for stmt in _side(collector.statements, test_code):
        if stmt.executemany or write_verb(stmt.sql) is None:
            continue
        if _writes_several_rows(stmt):
            continue
        site = stmt.callsite
        where = None if site is None else (site.filename, site.lineno)
        groups.setdefault((normalize(stmt.sql), where), []).append(stmt)
    units = _units(collector, scoped)
    found = []
    for (sql, _), all_stmts in groups.items():
        loops = (
            (stmts, writes)
            for stmts in _split(all_stmts, units)
            if (writes := _writes(stmts)) >= threshold and not _batching(stmts)
        )
        best, count, driven, _ = _largest(
            loops, KIND_WRITE_LOOP, sql, sieve, drive, _write_key
        )
        if best is None:
            continue
        verb = write_verb(best[0].sql)
        assert verb is not None
        found.append(
            WriteLoopFinding(
                sql,
                verb,
                count,
                best[0].callsite,
                _scope_count(best, scoped),
                scoped,
                best[0].orm,
                driven,
            )
        )
    return sorted(found, key=lambda f: -f.count)


def _writes(stmts: Sequence[StatementEvent]) -> int:
    """How many writes ``stmts`` count as: those of one ORM flush are one. The
    unit of work sends them one by one on a dialect without insertmanyvalues,
    and the code can only call flush() less often, not batch them further."""
    flushes = {s.flush for s in stmts if s.flush is not None}
    return len(flushes) + sum(1 for s in stmts if s.flush is None)


def _write_key(stmt: StatementEvent) -> object:
    """A write as the write-loop rule counts it: the statements of one flush
    are one."""
    return ("flush", stmt.flush) if stmt.flush is not None else id(stmt)


# Statements the database's own catalogs answer, which SQLAlchemy and Alembic
# run for schema reflection. The application cannot batch them, so the repeat
# rules do not count them (budgets and the report still do):
#   - a PRAGMA (SQLite: table_info, index_list, foreign_key_list, ...);
#   - a SHOW, DESCRIBE or DESC (MySQL and MariaDB: SQLAlchemy's has_table runs
#     DESCRIBE, its reflection SHOW CREATE TABLE and SHOW FULL TABLES);
#   - a read of a SQLite catalog table: sqlite_master, sqlite_schema,
#     sqlite_temp_master or sqlite_temp_schema, with or without main./temp.;
#   - a read of anything in the pg_catalog or information_schema schema
#     (PostgreSQL; information_schema also exists in MySQL and MariaDB).
# Matched on the normalized text, where string literals are already gone, so a
# value 'sqlite_master' in a WHERE clause does not hide a statement; nor do
# comments, CTEs or aliases (_SHADOWS_CATALOG). A statement that joins an
# application table with a real catalog is excluded too.
# Not excluded: PostgreSQL catalog tables read without the pg_catalog schema
# (pg_class on the search path).
_CATALOG = re.compile(
    r"""
      \A[\s(]*(?:PRAGMA|SHOW|DESCRIBE|DESC)\b
    | (?<![\w$.])(?:"?(?:main|temp)"?\s*\.\s*)?"?sqlite_(?:temp_)?(?:master|schema)"?(?![\w$])
    | (?<![\w$.])"?(?:pg_catalog|information_schema)"?\s*\.
    """,
    re.IGNORECASE | re.VERBOSE,
)


# Comments can name anything, and a statement may define a CTE or an alias with
# a catalog's name (WITH sqlite_master AS (...), FROM orders AS pg_catalog);
# neither makes the statement a catalog read.
_SQL_COMMENT = re.compile(r"/\*.*?\*/|--[^\n]*", re.DOTALL)
_SHADOWS_CATALOG = re.compile(
    r"""
      (?:\bWITH(?:\s+RECURSIVE)?|,)\s*"?(?:sqlite_(?:temp_)?(?:master|schema)
          |pg_catalog|information_schema)"?\s*(?:\([^()]*\)\s*)?AS\b
    | \bAS\s+"?(?:sqlite_(?:temp_)?(?:master|schema)|pg_catalog|information_schema)
          "?(?![\w$])
    """,
    re.IGNORECASE | re.VERBOSE,
)


@functools.lru_cache(maxsize=512)
def is_catalog_statement(sql: str) -> bool:
    """True for schema reflection that the repeat rules do not count."""
    sql = _SQL_COMMENT.sub(" ", sql)
    if _SHADOWS_CATALOG.search(sql):
        return False
    return _CATALOG.search(sql) is not None


# A SELECT that reads no table and takes no value (SELECT 1, SELECT now(),
# SELECT CURRENT_TIMESTAMP, SELECT 1 FROM DUAL) cannot be one query per item:
# a test or a wait loop repeats it to check a connection or a clock. The repeat
# rules do not count it when no run had bound parameters. Only literals and
# functions known to return the same kind of answer on every call qualify;
# anything else keeps the statement counted, among it a sequence or an id
# read once per row (nextval('seq'), seq.NEXTVAL, NEXT VALUE FOR seq,
# LAST_INSERT_ID(), lastval(), SCOPE_IDENTITY(), @@IDENTITY), a WHERE, and a
# FROM other than DUAL alone.
_PROBE_ITEM = r"""
    (?: \? | -?\d+(?:\.\d+)? | NULL | TRUE | FALSE
      | CURRENT_(?:TIMESTAMP|DATE|TIME|USER) | LOCAL(?:TIMESTAMP|TIME)
      | SYS(?:DATE|TIMESTAMP) | SESSION_USER | USER
      | (?: now | version | current_timestamp | current_database | current_schema
          | database | schema | utc_timestamp | sqlite_version | getdate
          | getutcdate | sysdatetime | pg_backend_pid | connection_id
        ) \s* \( \s* \)
    ) (?: \s+ AS \s+ "?\w+"? )?
"""
_PROBE = re.compile(
    rf"""\A [\s(]* SELECT \s+ {_PROBE_ITEM} (?: \s*,\s* {_PROBE_ITEM} )*
    (?: \s+ FROM \s+ "?DUAL"? )? [\s)]* ;? \s* \Z""",
    re.IGNORECASE | re.VERBOSE,
)


@functools.lru_cache(maxsize=512)
def _is_probe_text(sql: str) -> bool:
    return _PROBE.match(_SQL_COMMENT.sub(" ", sql)) is not None


def _has_parameters(stmt: StatementEvent) -> bool:
    if stmt.executemany:
        return True
    try:
        return stmt.parameters is not None and len(stmt.parameters) > 0  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001  # odd parameter values: count the statement
        return True


def _is_probe(key: str, stmts: Sequence[StatementEvent]) -> bool:
    """True for a group of runs of a table-free SELECT without parameters."""
    return _is_probe_text(key) and not any(_has_parameters(s) for s in stmts)


def _paginates(sql: str) -> bool:
    if _OFFSET.search(sql):
        return True
    return bool(_LIMIT.search(sql) and _RANGE.search(sql))


_PLAIN, _LIMIT_ROLE, _OFFSET_ROLE, _RANGE_ROLE = "plain", "limit", "offset", "range"
_ARRAY_ROLE = "array"


@functools.lru_cache(maxsize=512)
def _layout(
    sql: str,
) -> tuple[str, tuple[tuple[str, object, int], ...], tuple[int, ...]]:
    """The text that every run of a statement shares, and its parameters.

    Returns the text with ``IN`` lists collapsed and literal ``LIMIT`` and
    ``OFFSET`` values masked; one ``(role, key, in_list)`` per parameter: the
    role (plain, limit, offset, range or array), the key that finds its value in
    the driver's parameters, and the number of the ``IN`` list it belongs to (-1
    when none); and for each ``IN`` list its number of rows when it holds
    tuples, 0 when it holds plain values. Literal ``LIMIT`` and ``OFFSET``
    values become parameters with an ``int`` value as key.
    """
    found = list(_IN_LIST.finditer(sql))
    lists = [m.span() for m in found]
    rows = tuple(len(_IN_ROWS.findall(m.group("rows") or "")) for m in found)
    arrays = set() if _NOT.search(sql) else {m.end() for m in _ANY_ARRAY.finditer(sql)}
    slots: list[tuple[str, object, int]] = []
    position = 0
    for m in _BIND.finditer(sql):
        if m.group("pos") is not None:
            key: object = position
            position += 1
        elif m.group("name") is not None:
            key = m.group("name")
        elif m.group("colon") is not None:
            key = m.group("colon")
        elif m.group("num") is not None:
            key = int(m.group("num")) - 1
        else:
            continue  # a string literal or a quoted name
        start = m.start()
        in_list = next((i for i, (a, b) in enumerate(lists) if a <= start < b), -1)
        tail = sql[max(0, start - 40) : start]
        if in_list >= 0:
            role = _PLAIN
        elif _BEFORE_OFFSET.search(tail):
            role = _OFFSET_ROLE
        elif _BEFORE_LIMIT_COUNT.search(tail):
            role = _LIMIT_ROLE
        elif _BEFORE_LIMIT.search(tail):
            # LIMIT <offset>, <count> on MySQL: the first value is the offset
            comma = _BEFORE_LIMIT_ONLY.search(tail) and _COMMA_NEXT.match(sql, m.end())
            role = _OFFSET_ROLE if comma else _LIMIT_ROLE
        elif _BEFORE_RANGE.search(tail):
            role = _RANGE_ROLE
        elif start in arrays:
            role = _ARRAY_ROLE
        else:
            role = _PLAIN
        slots.append((role, key, in_list))
    for m in _PAGE_LITERAL.finditer(sql):
        limit = m.group(1).upper() == "LIMIT"
        if limit and m.group(3) is not None:  # MySQL's LIMIT <offset>, <count>
            slots.append((_OFFSET_ROLE, _Literal(int(m.group(2))), -1))
            slots.append((_LIMIT_ROLE, _Literal(int(m.group(3))), -1))
            continue
        offset = not limit or _COMMA_NEXT.match(sql, m.end())
        role = _OFFSET_ROLE if offset else _LIMIT_ROLE
        slots.append((role, _Literal(int(m.group(2))), -1))
    text = _PAGE_LITERAL.sub(_mask_page_literal, collapse_lists(sql))
    return text, tuple(slots), rows


def _mask_page_literal(m: re.Match[str]) -> str:
    if m.group(3) is not None and m.group(1).upper() == "LIMIT":
        return "LIMIT ?, ?"
    return f"{m.group(1)} ?" + m.group(0)[m.end(2) - m.start() :]


@dataclass(frozen=True, slots=True)
class _Literal:
    """A value written in the statement text, not bound."""

    value: int


@dataclass(frozen=True, slots=True)
class _Run:
    """One run of a statement, its parameter values sorted by what they do."""

    fixed: tuple[object, ...]  # the shared text and the plain values (repr)
    limits: tuple[object, ...]
    cursor: tuple[Any, ...]  # OFFSET values, then range bounds, in text order
    offsets: tuple[Any, ...]
    bounds: tuple[Any, ...]  # the range bounds (keyset cursors) alone
    # the values of each IN list (repr), a tuple per row in a list of tuples, and
    # of each array of an = ANY(...)
    lists: tuple[tuple[object, ...], ...]


_MISSING = object()


def _value(parameters: object, key: object) -> object:
    if isinstance(key, _Literal):
        return key.value
    # The exact types first: a check against an ABC costs more than the rest,
    # and an IN list of 500 keys asks 500 times.
    kind = type(parameters)
    if kind is dict:
        return parameters.get(key, _MISSING)  # type: ignore[attr-defined]
    if (kind is tuple or kind is list) and type(key) is int:
        if 0 <= key < len(parameters):  # type: ignore[arg-type]
            return parameters[key]  # type: ignore[index]
        return _MISSING
    if isinstance(parameters, Mapping):
        return parameters.get(key, _MISSING)
    if (
        isinstance(parameters, Sequence)
        and not isinstance(parameters, (str, bytes))
        and isinstance(key, int)
        and 0 <= key < len(parameters)
    ):
        return parameters[key]
    return _MISSING


def _run(stmt: StatementEvent) -> _Run | None:
    """The parameters of one run by role, or None when they cannot be read."""
    text, slots, rows = _layout(stmt.sql)
    plain: list[str] = []
    limits: list[object] = []
    cursor: list[Any] = []
    offsets: list[Any] = []
    bounds: list[Any] = []
    lists: dict[int, list[str]] = {}
    arrays: list[tuple[object, ...]] = []
    for role, key, in_list in slots:
        value = _value(stmt.parameters, key)
        if value is _MISSING:
            return None
        if in_list >= 0:
            lists.setdefault(in_list, []).append(repr(value))
        elif role == _LIMIT_ROLE:
            limits.append(value)
        elif role == _OFFSET_ROLE:
            offsets.append(value)
            cursor.append(value)
        elif role == _RANGE_ROLE:
            cursor.append(value)
            bounds.append(value)
        elif role == _ARRAY_ROLE and isinstance(value, (list, tuple)):
            arrays.append(tuple(repr(v) for v in value))
        else:
            plain.append(repr(value))
    return _Run(
        (text, *plain),
        tuple(limits),
        tuple(cursor),
        tuple(offsets),
        tuple(bounds),
        (*(_rows(lists[i], rows[i]) for i in sorted(lists)), *arrays),
    )


def _rows(values: list[str], rows: int) -> tuple[object, ...]:
    """The values of one IN list: one by one, or per row in a list of tuples."""
    if rows == 0:
        return tuple(values)
    width = len(values) // rows
    return tuple(tuple(values[i : i + width]) for i in range(0, len(values), width))


def _step(before: Any, after: Any) -> int:
    """1 when ``after`` is larger, -1 when smaller, 0 when equal."""
    return int(after > before) - int(after < before)


def _walks(runs: Sequence[_Run]) -> bool:
    """Pagination: the runs walk through one result, page by page.

    Everything but the cursor (the ``OFFSET`` or the keyset bound) is the same
    in every run, the cursor moves the same way from page to page by at least
    a page (an integer keyset bound included), and a page holds more than one
    row. The walk may start again from its first cursor once (a test that
    reads the same list twice); the same walk run more often is a loop.
    ``LIMIT 1 OFFSET n``, one row per statement, is a loop, not pagination.
    """
    first = runs[0]
    if not first.cursor:
        return False
    if any(r.fixed != first.fixed or r.lists != first.lists for r in runs):
        return False
    if any(repr(r.limits) != repr(first.limits) for r in runs):
        return False
    if not first.limits and not first.offsets:
        return False  # a range condition without LIMIT is a filter, not a page
    sizes = [v for v in first.limits if _is_int(v)]
    if any(size <= 1 for size in sizes):
        return False
    page = min(sizes, default=None)
    direction, length, restarts, ended = 0, 1, 0, False
    for before, after in itertools.pairwise(runs):
        step = _step(before.cursor, after.cursor)
        if step == 0:
            return False  # the same page again
        if length > 1 and step != direction:
            # A new walk: it must start where the first one did.
            if after.cursor != first.cursor:
                return False
            restarts += 1
            if restarts > 1:
                return False  # the same walk in a loop: a loop-invariant query
            direction, length, ended = 0, 1, False
            continue
        if ended:
            return False  # a short keyset step can only end a walk
        if page is not None and before.offsets != after.offsets:
            moved = [
                abs(b - a)
                for a, b in zip(before.offsets, after.offsets, strict=True)
                if isinstance(a, int) and isinstance(b, int)
            ]
            if any(m < page for m in moved):
                return False  # pages overlap: a sliding window, not paging
        if before.bounds != after.bounds:
            distance = _keyset_moved(before.bounds, after.bounds)
            if distance is None or page is None:
                return False  # a string or date bound: its step says nothing
            # The page before a short step was not full, so it was the last.
            ended = distance < page
        direction, length = step, length + 1
    return length > 1


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _keyset_moved(before: Sequence[Any], after: Sequence[Any]) -> int | None:
    """How far a keyset cursor moved, or None when that cannot be measured.

    The next cursor of a keyset walk is the last key of the page before, so on
    a unique integer key it moves by at least the page size after every full
    page; only the last page, the one that was not full, moves it less. A
    bound that moves by less again and again (each row of a loop,
    ``WHERE id > :row_id LIMIT 3``) is not paging. A string or a date bound
    cannot be measured.
    """
    steps: list[int] = []
    for a, b in zip(before, after, strict=True):
        if a == b:
            continue
        if not (_is_int(a) and _is_int(b)):
            return None
        steps.append(abs(b - a))
    return min(steps, default=None)


def _partitions(runs: Sequence[_Run]) -> bool:
    """Chunked ``IN``: the runs load slices of one list of keys.

    One ``IN`` list differs from run to run and everything else is the same (or
    several do, each of them so: the same ids as sender and as receiver); the
    lists do not share a value; and every list has the same size, at least
    ``MIN_CHUNK``, except one shorter list (the remainder). The array of an
    ``= ANY(...)`` is such a list.
    """
    first = runs[0]
    if not first.lists:
        return False
    for r in runs:
        if (r.fixed, r.cursor, len(r.lists)) != (
            first.fixed,
            first.cursor,
            len(first.lists),
        ):
            return False
        if repr(r.limits) != repr(first.limits):
            return False
    varying = [
        i
        for i in range(len(first.lists))
        if any(r.lists[i] != first.lists[i] for r in runs)
    ]
    return bool(varying) and all(_chunked([r.lists[i] for r in runs]) for i in varying)


def _chunked(chunks: Sequence[tuple[object, ...]]) -> bool:
    """Whether the lists are the chunks of one longer list, see _partitions."""
    size = max(len(c) for c in chunks)
    if size < MIN_CHUNK or sum(len(c) != size for c in chunks) > 1:
        return False
    seen: set[object] = set()
    for chunk in chunks:
        seen.update(chunk)
    return len(seen) == sum(len(c) for c in chunks)


def _batching(stmts: Sequence[StatementEvent]) -> bool:
    """True when the runs of one statement shape are pagination or chunks.

    Read from the statements and their bound parameters only; anything that
    cannot be read (an unknown placeholder style, missing parameters) counts as
    not batching, so the statements are reported as before.
    """
    if len(stmts) < 2:
        return False
    sql = stmts[0].sql
    pages = _paginates(sql)
    if not (pages or _IN_LIST.search(sql) or _ANY_ARRAY.search(sql)):
        return False
    try:
        runs = []
        for stmt in stmts:
            run = _run(stmt)
            if run is None:
                return False
            runs.append(run)
            # two runs that are no chunks of one list settle it for all of them
            if len(runs) == 2 and not pages and not _partitions(runs):
                return False
        return (pages and _walks(runs)) or _partitions(runs)
    except Exception:  # noqa: BLE001  # odd parameter values: report as before
        return False


def _repeat_groups(
    collector: QueryCollector, test_code: bool | None = None
) -> dict[str, list[StatementEvent]]:
    """The statements the repeat rules count, by normalized text.

    Writes, transaction control (BEGIN, COMMIT, SAVEPOINT, ...), DDL and
    schema reflection are left out: a loop that commits each pass runs one
    BEGIN and one COMMIT per pass, and Alembic's batch mode makes a table's
    indexes again in each migration that copies it. Budgets still count them.
    """
    groups: dict[str, list[StatementEvent]] = {}
    for stmt in _side(collector.statements, test_code):
        if stmt.relationship is not None or stmt.column_load:
            continue
        if write_verb(stmt.sql) or is_transaction_control(stmt.sql):
            continue
        groups.setdefault(normalize(stmt.sql), []).append(stmt)
    return {
        key: g
        for key, g in groups.items()
        if not is_catalog_statement(key)
        and not is_schema_change(g[0].sql)
        and not _is_probe(key, g)
    }


def _small_repeat_findings(
    collector: QueryCollector,
    small: int,
    threshold: int,
    scoped: bool = False,
    skip: frozenset[str] = frozenset(),
    sieve: Sieve | None = None,
    test_code: bool | None = None,
    drive: bool = False,
    through: bool = False,
) -> list[RepeatFinding]:
    """A few runs of one statement from one line, each with other parameters.

    Between ``small`` and ``threshold - 1`` runs: the repeat rule's threshold
    would not report them. Only a loop looks like this, so the rule asks for
    one call site and a different set of parameters (or literals) each time,
    and leaves pagination alone. ``through``: only statements built from one
    related manager's queryset (StatementEvent.through) for ``small`` or more
    parents, from any lines, as the relationship-load rule counts the loads
    of a relation.
    """
    units = _units(collector, scoped)
    found: list[RepeatFinding] = []
    for key, all_stmts in _repeat_groups(collector, test_code).items():
        if key in skip or _paginates(all_stmts[0].sql):
            continue
        loops = (
            (stmts, len(stmts))
            for stmts in _split(all_stmts, units)
            if small <= len(stmts) < threshold
            and not _batching(stmts)
            and (_through_loop(stmts, small) if through else _one_line_loop(stmts))
        )
        best, count, driven, _ = _largest(loops, KIND_REPEAT, key, sieve, drive)
        if best is not None:
            found.append(
                RepeatFinding(
                    key,
                    count,
                    best[0].callsite,
                    True,
                    _scope_count(best, scoped),
                    scoped,
                    best[0].orm,
                    driven,
                    _shared(s.through for s in best),
                    _shared(s.through_lookup for s in best),
                    changing=_changing(best),
                )
            )
    return sorted(found, key=lambda f: -f.count)


def _one_line_loop(stmts: Sequence[StatementEvent]) -> bool:
    """Whether ``stmts`` ran at one line, each with other parameters or literals."""
    site = _shared(
        s.callsite and (s.callsite.filename, s.callsite.lineno) for s in stmts
    )
    if site is None:
        return False
    try:
        runs = {(_WS.sub(" ", s.sql), repr(s.parameters)) for s in stmts}
    except Exception:  # noqa: BLE001  # a parameter without a repr: unknown
        return False
    return len(runs) == len(stmts)


def _through_loop(stmts: Sequence[StatementEvent], small: int) -> bool:
    """Whether ``stmts`` were built from one relation's related managers and read
    ``small`` or more parents of one query line, or, for parents whose query
    is unknown, at one line: a loop over the parents, not a few lookups of
    one parent, nor straight-line code with a parent of its own at each line
    (as ``_n_plus_one_groups`` groups the loads of a relation)."""
    if _shared(s.through for s in stmts) is None:
        return False
    groups: dict[object, set[object]] = {}
    for stmt in stmts:
        key = stmt.through_from or ("read", stmt.callsite)
        groups.setdefault(key, set()).add(stmt.through_parent)
    return any(len(parents) >= small for parents in groups.values())


def _repeat_findings(
    collector: QueryCollector,
    threshold: int,
    scoped: bool = False,
    sieve: Sieve | None = None,
    test_code: bool | None = None,
    drive: bool = False,
) -> tuple[list[RepeatFinding], set[str]]:
    """The findings, and the statements a finding inside ignore() blocks had."""
    units = _units(collector, scoped)
    found: list[RepeatFinding] = []
    hidden: set[str] = set()
    for key, all_stmts in _repeat_groups(collector, test_code).items():
        loops = (
            (stmts, len(stmts))
            for stmts in _split(all_stmts, units)
            if len(stmts) >= threshold and not _batching(stmts)
        )
        best, count, driven, held = _largest(loops, KIND_REPEAT, key, sieve, drive)
        if best is None:
            if held:
                hidden.add(key)
            continue
        site = next((s.callsite for s in best if s.callsite), None)
        found.append(
            RepeatFinding(
                key,
                count,
                site,
                False,
                _scope_count(best, scoped),
                scoped,
                best[0].orm,
                driven,
                _shared(s.through for s in best),
                _shared(s.through_lookup for s in best),
                _same_question(best),
                _constant(best),
                _changing(best),
            )
        )
    return sorted(found, key=lambda f: -f.count), hidden


# What may answer anew every time, with the same parameters: a function (only the
# words that take a bracket without being one, the aggregates and a few plain
# functions of their arguments are known not to), a sequence, a clock, a server
# variable; and FOR UPDATE, which takes rows from a queue.
_ANEW = re.compile(
    r"""(?<![\w"])(?!(?:SELECT|FROM|JOIN|ON|USING|WHERE|AND|OR|NOT|IN|EXISTS|AS|BY
        |HAVING|UNION|ALL|DISTINCT|COUNT|SUM|AVG|MIN|MAX
        |COALESCE|NULLIF|CAST|ROUND|ABS|LOWER|UPPER|LENGTH|TRIM)\b)["\w]+\s*\(
    | \b(?:FOR|NEXTVAL|CURRVAL|CURRENT_\w+|LOCALTIME\w*|SYSDATE|SYSTIMESTAMP)\b
    | @@""",
    re.IGNORECASE | re.VERBOSE,
)


def _same_question(stmts: Sequence[StatementEvent]) -> bool:
    """Whether every run had the same text and the same known parameters, and
    its answer depends on the rows alone."""
    first = stmts[0]
    if first.parameters is None or _ANEW.search(_STRING.sub("?", first.sql)):
        return False
    return _constant(stmts)


def _constant(stmts: Sequence[StatementEvent]) -> bool:
    """Whether every run had the same text and parameters."""
    first = stmts[0]
    if any(s.sql != first.sql for s in stmts):
        return False
    try:
        parameters = repr(first.parameters)
        return all(repr(s.parameters) == parameters for s in stmts)
    except Exception:  # noqa: BLE001  # a parameter without a repr: unknown
        return False


# A value in the statement text: a literal, or a parameter as _BIND reads it.
_SLOT = re.compile(
    rf"(?P<comment>--|/\*)|`[^`]*`|{_BIND.pattern}|(?P<number>{_NUMBER.pattern})",
    re.IGNORECASE,
)
_WHERE = re.compile(r"\bWHERE\b", re.IGNORECASE)
# The column of ``column = value``, searched on the text before the value.
_BEFORE_VALUE = re.compile(rf"""([\w."`]+)\s*=\s*{_CAST_OPEN}-?$""", re.IGNORECASE)


def _changing(stmts: Sequence[StatementEvent]) -> tuple[str, ...] | None:
    """What the values that differ between the runs are compared with: the column
    of ``column = value``, "" for any other place, "?" ahead of the first WHERE.
    None when it is not known.

    By place in the text, so a parameter used twice counts twice. Reads every
    run, so it is asked for a finding only.
    """
    sql = stmts[0].sql
    slots = _slots(sql)
    if slots is None or _IN_LIST.search(sql):
        return None
    changed: set[int] = set()
    try:
        first = _values(stmts[0])
        for stmt in stmts:
            values = _values(stmt)
            if values != first:
                pairs = enumerate(zip(first, values, strict=True))
                changed.update(i for i, (a, b) in pairs if a != b)
    except Exception:  # noqa: BLE001  # a value that is missing or has no repr
        return None
    where = _WHERE.search(sql)
    places = []
    for start in (slots[i][0] for i in sorted(changed)):
        column = _BEFORE_VALUE.search(sql[max(0, start - 200) : start])
        if where is not None and start < where.start():
            places.append("?")
        else:
            places.append(column[1] if column else "")
    return tuple(places)


@functools.lru_cache(maxsize=512)
def _slots(sql: str) -> tuple[tuple[int, object, str], ...] | None:
    """Where each value stands in the text, with the key of a parameter
    (``_value``) or the text of a literal; None with a comment, which may hold
    one."""
    found: list[tuple[int, object, str]] = []
    position = 0
    for m in _SLOT.finditer(sql):
        if m["comment"]:
            return None
        key: object = m["name"] or m["colon"]
        if m["pos"]:
            key, position = position, position + 1
        elif m["num"]:
            key = int(m["num"]) - 1
        elif key is None and not (m["number"] or m[0].startswith("'")):
            continue  # a quoted name
        found.append((m.start(), key, m[0]))
    return tuple(found)


def _values(stmt: StatementEvent) -> list[str]:
    """Each value of one run, as its repr or its text."""
    values = []
    for _, key, literal in _slots(stmt.sql) or ():
        value = literal if key is None else _value(stmt.parameters, key)
        if value is _MISSING:
            raise LookupError
        values.append(repr(value))
    return values


def detect(
    collector: QueryCollector,
    *,
    relationship_threshold: int,
    repeat_threshold: int,
    column_load_threshold: int = DEFAULT_COLUMN_LOAD_THRESHOLD,
    small_repeat_threshold: int | None = None,
    write_loop_threshold: int | None = None,
    scope: str = SCOPE_TEST,
    sieve: Sieve | None = None,
    test_code: bool | None = None,
) -> list[Detection]:
    """Run the count rules; ``scope`` is "test" (all) or "session" (per Session).

    With a ``sieve``, a finding whose events all ran inside ``ignore()``
    blocks for its kind is left out, and the sieve notes those blocks. Not
    when the collector stopped storing events (``max_events``): the events it
    only counted may have run outside the blocks.

    ``test_code`` False counts only the statements and loads of the
    application, True only those of the test code (``StatementEvent.test_code``),
    None all of them. With False, a finding whose repetition test code drives
    (see _driven) is marked ``driven``: it belongs with the test code's.
    """
    if collector.truncated:
        sieve = None
    scoped = scope == SCOPE_SESSION
    drive = test_code is False
    findings: list[Detection] = []
    findings.extend(
        _relationship_findings(
            collector, relationship_threshold, scoped, sieve, test_code, drive
        )
    )
    findings.extend(
        _column_load_findings(
            collector, column_load_threshold, scoped, sieve, test_code, drive
        )
    )
    repeats, hidden = _repeat_findings(
        collector, repeat_threshold, scoped, sieve, test_code, drive
    )
    findings.extend(repeats)
    skip = frozenset(f.sql for f in repeats) | hidden
    small: int | None = None
    if small_repeat_threshold is not None and small_repeat_threshold < repeat_threshold:
        small = small_repeat_threshold
        smalls = _small_repeat_findings(
            collector,
            small_repeat_threshold,
            repeat_threshold,
            scoped,
            skip,
            sieve,
            test_code,
            drive,
        )
        findings.extend(smalls)
        skip |= {f.sql for f in smalls}
    # A queryset built from a related manager's per item (Django:
    # author.books.filter(...) in a loop) is a query of its own, no read of
    # the relation, but a loop over the parents as a lazy load is: reported
    # from the relationship threshold, as it was as a relationship-load
    if relationship_threshold < repeat_threshold and (
        small is None or small > relationship_threshold
    ):
        findings.extend(
            _small_repeat_findings(
                collector,
                max(relationship_threshold, 2),
                repeat_threshold if small is None else small,
                scoped,
                skip,
                sieve,
                test_code,
                drive,
                through=True,
            )
        )
    if write_loop_threshold is not None:
        findings.extend(
            _write_loop_findings(
                collector, write_loop_threshold, scoped, sieve, test_code, drive
            )
        )
    return findings
