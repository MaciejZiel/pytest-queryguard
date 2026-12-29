from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .partial import PartialIndex

if TYPE_CHECKING:
    from .blocks import IgnoreBlock

# Every event carries the ignore() blocks active in the thread or task that
# recorded it (blocks.current()), innermost last; () outside any block.


# Which ORM integration recorded an event (StatementEvent.orm and the others).
ORM_SQLALCHEMY = "sqlalchemy"
ORM_DJANGO = "django"


@dataclass(frozen=True, slots=True, kw_only=True)
class CallSite:
    """A source location. Its fields are public API; its constructor is not.

    ``callers`` are the application lines that called it, innermost first, up
    to the test (``queryguard_stack_depth`` of them), as seen the first time
    the line ran along the same callers in the measurement. They are not
    part of the location's identity.
    """

    filename: str
    lineno: int
    function: str
    callers: tuple[CallSite, ...] = field(default=(), compare=False, repr=False)


@dataclass(slots=True, frozen=True)
class LoopSite:
    """Where a statement that blocked a running event loop ran (sync_in_async.py).

    ``site`` is the first application frame, with the callers of this run.
    ``function``
    is what a fix changes: the application's ``async def`` (or async
    generator) nearest to the statement on the stack, at its running line.
    With none on the stack and no ``site`` either (no line of the
    application ran the statement, such as a lazy load while the framework
    serialized the response of an endpoint that returned), the endpoint of
    the ASGI request (``endpoint`` True), else the nearest async function of
    a library. Else None: the finding names ``site``.
    """

    site: CallSite | None
    function: CallSite | None
    endpoint: bool = False


@dataclass(slots=True, frozen=True)
class CartesianLoadEvent:
    """One SELECT that joins two or more collections side by side.

    ``collections`` are the joined collection paths, each a tuple of
    ``(Class.relationship, loader)`` steps from the query's entity; ``root``
    is the entity's class name.
    """

    collections: tuple[tuple[tuple[str, str], ...], ...]
    root: str
    callsite: CallSite | None
    ignores: tuple[IgnoreBlock, ...] = ()


@dataclass(slots=True)
class StatementEvent:
    sql: str
    callsite: CallSite | None
    relationship: str | None
    # Seconds between the before and after cursor-execute events; None until
    # the statement has finished (or when it never did, because it raised).
    duration: float | None = None
    # True when the statement loaded columns of an instance that already
    # existed (a deferred column, or attributes expired by commit or expire()).
    column_load: bool = False
    # True when the statement is the lazy load of `relationship`; False for the
    # query of an eager loader (selectinload, subqueryload) that carries the
    # same relationship label.
    lazy_load: bool = False
    # The bound parameters as the driver got them (not copied); None for
    # executemany, which can be large. Compared by the small-repeat rule.
    parameters: object = None
    # True when the driver ran the statement for a list of parameter sets.
    executemany: bool = False
    # Which ORM flush issued the statement (a number, the same for every
    # statement of one flush); None for a statement outside a flush.
    flush: int | None = None
    # The Session (or, without one, the connection checkout) the statement ran
    # in: a number, the same for every statement of that Session. None when
    # unknown. See listeners.scope_of_connection().
    scope: int | None = None
    ignores: tuple[IgnoreBlock, ...] = ()
    # The application lines it ran from, innermost first, up to the test
    # (callsite.find_origin): runs with the same lines are passes of one
    # loop. None when unknown.
    path: tuple[tuple[str, int, int, bool], ...] | None = None
    # True when every application frame it ran from is test code: the test
    # module, a conftest.py, a factory, a helper under tests/ (callsite.TestCode).
    test_code: bool = False
    # The ORM integration that recorded it: ORM_SQLALCHEMY or ORM_DJANGO. It
    # picks the wording of a finding's fix; the rules do not read it.
    orm: str = "sqlalchemy"
    # The call that test code made into the application it ran in
    # (callsite.Origin.call); None when unknown. See detectors._driven.
    call: int | None = field(default=None, compare=False)
    # True when it ran while an asyncio event loop was running in its thread,
    # outside SQLAlchemy's async bridge: a sync Session in async code, which
    # blocks the loop (sync_in_async.py). Only set while that check is on.
    blocking: bool = False
    # Where a blocking statement ran, found when it ran; None when unknown
    # (a caller that only sets ``blocking``).
    loop_site: LoopSite | None = field(default=None, compare=False)
    # The relation whose related manager the query was built from, when it is
    # no read of the relation (Django: ``author.books.filter(...)``, label
    # ``Author.books``): picks the fix of a repeated-statement finding.
    through: str | None = field(default=None, compare=False)
    # The parent whose related manager it was (RelationshipLoadEvent.parent_key)
    through_parent: object = field(default=None, compare=False)
    # (query class, lookup) of the parent query a Prefetch of the relation
    # goes on: ("Event", "schedules__talks")
    through_lookup: tuple[str, str] | None = field(default=None, compare=False)
    # The query line that loaded that parent (ParentLoad.callsite), if known
    through_from: CallSite | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class ParentLoad:
    """Where the parent of a lazy load came from, for the fix hint."""

    # The query that loaded the parent; for a parent reached through other
    # relationships, the query at the start of that chain. None when unknown.
    callsite: CallSite | None
    # The class that query selected ("Order"), and the relationships from it to
    # the parent as (label, scalar): (("Order.customer", True),). root is None
    # when the way is unknown or cannot be written as a loader option chain.
    root: str | None = None
    path: tuple[tuple[str, bool], ...] = ()
    # The collector generation its origin was noted in: a measurement that
    # started later (a record_queries() block) does not use it.
    noted: int = field(default=0, compare=False)
    # The class the query selected when root is None because the relationship
    # belongs to a subclass of it (Engineer.tools after select(Worker)).
    base: str | None = None


@dataclass(frozen=True, slots=True)
class RelationshipLoadEvent:
    relationship: str
    parent_key: object
    callsite: CallSite | None
    scalar: bool = False  # many-to-one or one-to-one, not a collection
    scope: int | None = None  # the Session that lazy-loaded it
    parent: ParentLoad | None = None  # None when nothing is known about it
    ignores: tuple[IgnoreBlock, ...] = ()
    # The test lines that called the application (callsite.Origin.entry):
    # lazy loads are told apart by these only, see detectors._split.
    entry: tuple[tuple[str, int, int, bool], ...] | None = None
    test_code: bool = False  # as StatementEvent.test_code
    orm: str = "sqlalchemy"  # see StatementEvent.orm
    call: int | None = field(default=None, compare=False)  # as StatementEvent.call
    # The application lines from the read outwards to the test, as (file,
    # line). Loads of parents whose query is unknown are grouped by it, so
    # one helper that two lines of the test call is not a loop; loads of
    # parents of a known query by that query's line and it (query_line), so
    # one lookup helper called from two lines is not either. None: grouped by
    # the lines alone (SQLAlchemy).
    read_path: tuple[tuple[str, int], ...] | None = field(default=None, compare=False)
    # The whole call path of the load (callsite.Origin.path): which lines of
    # one call of the application read it, see detectors._driven.
    path: tuple[tuple[str, int, int, bool], ...] | None = field(
        default=None, compare=False
    )
    # Django: the relation's name in a lookup, which differs from the attribute
    # of a reverse one ("book" for author.book_set).
    query_name: str | None = field(default=None, compare=False)


def query_line(load: RelationshipLoadEvent) -> object:
    """How loads of parents of a known query are grouped: by the query's line
    and the call path of the read (``read_path``, Django), which every pass of
    a loop shares; None when the parent's query is unknown."""
    parent = load.parent
    if parent is None or parent.callsite is None:
        return None
    return (parent.callsite, load.read_path)


def read_key(load: RelationshipLoadEvent) -> object:
    """How loads of parents of unknown origin are grouped: by the reading line,
    and by the call path to it when the integration records one (Django);
    None for a load read at no line of the application."""
    if load.callsite is None:
        return None
    return (load.callsite, load.read_path)


# What made the instance load columns again.
CAUSE_DEFERRED = "deferred"  # a deferred column, or one a query option left out
CAUSE_EXPIRED = "expired"  # the whole instance: commit(), expire(obj) or expire_all()
# Some columns only: a session.expire(obj, [names]), or a query whose rows did
# not have them (from_statement(), an aliased subquery). SQLAlchemy marks both
# the same way, so the plugin does not tell them apart.
CAUSE_UNLOADED = "deferred or expired"
CAUSE_REFRESH = "refresh"  # session.refresh(), with or without attribute names
# columns of a subclass that a query of its base class did not select
# (joined- or single-table inheritance without with_polymorphic)
CAUSE_POLYMORPHIC = "polymorphic"


@dataclass(slots=True)
class ColumnLoadEvent:
    """An instance that went back to the database for some of its columns."""

    owner: str  # the mapped class, "Child"
    attributes: tuple[str, ...]  # the attributes loaded, sorted
    cause: str  # one of the CAUSE_* values
    instance_key: object
    callsite: CallSite | None
    sql: str | None = None  # set when the statement runs
    scope: int | None = None  # the Session that loaded the columns
    ignores: tuple[IgnoreBlock, ...] = ()
    base: str | None = None  # the class the query selected, for CAUSE_POLYMORPHIC
    single_table: bool = False  # CAUSE_POLYMORPHIC: the columns are in its table
    # The test lines that called the application (callsite.Origin.entry):
    # lazy loads are told apart by these only, see detectors._split.
    entry: tuple[tuple[str, int, int, bool], ...] | None = None
    test_code: bool = False  # as StatementEvent.test_code
    orm: str = "sqlalchemy"  # see StatementEvent.orm
    call: int | None = field(default=None, compare=False)  # as StatementEvent.call
    # as RelationshipLoadEvent.path
    path: tuple[tuple[str, int, int, bool], ...] | None = field(
        default=None, compare=False
    )
    # CAUSE_REFRESH: the relationships session.refresh(obj, [names]) named, as
    # (label, scalar), when it named nothing else
    relationships: tuple[tuple[str, bool], ...] = ()
    primary_key: str | None = None  # CAUSE_REFRESH: its attribute, when it is one


@dataclass(frozen=True, slots=True)
class IndexKey:
    """One key column of a suggested index."""

    column: str  # as the plan prints it: quoted when it needs quotes
    suffix: str = ""  # " DESC", " DESC NULLS LAST", ... where the order matters


@dataclass(frozen=True, slots=True)
class Verification:
    """What hypopg answered for a suggested index, estimated on the plan's statement.

    ``used`` is None when nothing was verified (``error`` says why, if it
    failed). The costs are the planner's estimates for the whole statement
    with sequential scans allowed, without and with the hypothetical index;
    ``used`` is asked with them off, as the check does.
    """

    used: bool | None = None
    cost_before: float | None = None
    cost_after: float | None = None
    scan: str | None = None  # the plan node type that reads the hypothetical index
    size: int | None = None  # estimated size of the index in bytes
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Advice:
    """A suggested index for one finding, or why none is suggested."""

    keys: tuple[IndexKey, ...] = ()
    where: str | None = None  # the predicate of a partial index
    create_sql: str | None = None
    alembic: str | None = None
    skipped: str | None = None  # why no index is suggested
    verification: Verification | None = None


@dataclass(frozen=True, slots=True)
class ScanIssue:
    """A plan node that reads a whole table although the statement narrows it."""

    schema: str | None
    table: str
    node: str  # "Seq Scan" or "Index Scan using orders_pkey"
    kind: str  # "filter" or "index condition"
    condition: str
    column: str | None  # the column for a CREATE INDEX hint, when obvious
    show_schema: bool = True  # False when the table is in the current schema
    expression: bool = False  # the column sits in a function or a non-text cast
    # Set when the plan walks an existing index or primary key that the filter
    # cannot use ("index ix_orders_created_at", "primary key"); the table is
    # then not read in full, the index is. SQLite and PostgreSQL.
    index: str | None = field(default=None, compare=False)
    # What the index advisor works from; not part of the issue's identity.
    alias: str = field(default="", compare=False)
    conditions: tuple[str, ...] = field(default=(), compare=False)
    sort_keys: tuple[str, ...] = field(default=(), compare=False)
    limit: bool = field(default=False, compare=False)
    advice: Advice | None = field(default=None, compare=False)
    # what to do instead when no index can serve the condition as it is written
    instead: str | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class ScanEvent:
    issue: ScanIssue
    sql: str
    callsite: CallSite | None
    ignores: tuple[IgnoreBlock, ...] = ()
    # the key the index check explained the statement under (see
    # QueryCollector.index_runs)
    key: object = field(default=None, compare=False)


@dataclass(slots=True)
class Catalog:
    """What the index check read from the system catalogs, for one engine."""

    # (schema, index) -> first key column of a btree index, or None
    leading: dict[tuple[str, str], str | None] = field(default_factory=dict)
    # (schema, table) -> names of its varchar columns
    varchar: dict[tuple[str, str], frozenset[str]] = field(default_factory=dict)
    # (schema, table) -> its valid partial indexes (see partial.py)
    partial: dict[tuple[str, str], tuple[PartialIndex, ...]] = field(
        default_factory=dict
    )
    # (schema, table) of a partition -> (schema, table) of its partitioned
    # root; None for a table that is not a partition
    roots: dict[tuple[str, str], tuple[str, str] | None] = field(default_factory=dict)
    # (installed, available) versions of the hypopg extension; None until read
    hypopg: tuple[str | None, str | None] | None = None
