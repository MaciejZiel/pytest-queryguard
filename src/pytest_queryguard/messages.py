from __future__ import annotations

import itertools
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from . import keys
from .detectors import (
    ColumnLoadFinding,
    Detection,
    RelationshipFinding,
    RepeatFinding,
    WriteLoopFinding,
    normalize,
)
from .errors import Failure, UnsupportedVersion
from .events import (
    CAUSE_DEFERRED,
    CAUSE_POLYMORPHIC,
    CAUSE_REFRESH,
    CAUSE_UNLOADED,
    ORM_DJANGO,
    Advice,
    CallSite,
    ScanEvent,
    ScanIssue,
    StatementEvent,
    Verification,
)
from .findings import (
    DOCS_URL,
    KIND_CARTESIAN_LOAD,
    KIND_COLUMN_LOAD,
    KIND_MISSING_INDEX,
    KIND_QUERYSET_LEN,
    KIND_RELATIONSHIP,
    KIND_REPEAT,
    KIND_SYNC_IN_ASYNC,
    KIND_UNUSED_COLUMNS,
    KIND_UNUSED_EAGER_LOAD,
    KIND_WRITE_LOOP,
    Finding,
    IndexAdvice,
    SourceFix,
    Stack,
    docs_url,
)
from .indexes import table_label
from .sqltext import PARAMETER, skip_prefix, write_verb

_SQL_LIMIT = 200
_REPEAT_FIX = [
    "  fix: fetch all rows in one query (WHERE id IN (...)) instead of in a loop"
]
_BATCHED_FIX = [
    "  fix: this query already fetches several rows with IN (...), so it is the",
    "       calls that repeat: call it once with all the ids, or combine the calls",
]
_REPEAT_FIX_DJANGO = [
    "  fix: fetch all rows in one query instead of in a loop, e.g.",
    "       Model.objects.in_bulk(ids) or Model.objects.filter(pk__in=ids)",
]
# the latest row of each key: IN (...) would fetch all the rows of every key
_FIRST_ROWS_FIX = [
    "  fix: each run reads the first rows of one key: number the rows of every key",
    "       in one query and keep the first, e.g.",
    "       n = func.row_number().over(",
    "           partition_by=Model.key, order_by=Model.day.desc()).label('n')",
    "       ranked = select(Model, n).where(Model.key.in_(keys)).subquery()",
    "       first = aliased(Model, ranked)",
    "       rows = session.scalars(select(first).where(ranked.c.n == 1))",
]
_FIRST_ROWS_FIX_DJANGO = [
    "  fix: each run reads the first rows of one key: number the rows of every key",
    "       in one query and keep the first, e.g.",
    '       Model.objects.annotate(n=Window(RowNumber(), partition_by="key",',
    '           order_by="-day")).filter(key__in=keys, n=1)',
]
# the same for a key the models do not know, in the SQL of the statement
_FIRST_ROWS_SQL = """\
  fix: each run reads the first rows of one {key}: number the rows of every
       value in one query and keep the first, e.g.
       SELECT * FROM (SELECT ..., row_number() OVER (PARTITION BY {key}
           ORDER BY {order}) AS rn FROM ... WHERE {key} IN (...)) ranked
       WHERE {keep} ORDER BY rn
       (rn <= 1 for LIMIT 1, rn <= 5 for LIMIT 5; needs window functions, as in
       PostgreSQL, SQLite 3.25, MySQL 8 and newer)"""
_IF_UNIQUE = "       If {0} is unique, WHERE {0} IN (...) is enough"
# GROUP BY another column than the key: one IN (...) would add up all the keys
_GROUP_FIX = [
    "  fix: run it once for all the values: WHERE column IN (...) for the column the",
    "       statement filters on, and add that column to the SELECT list and to GROUP BY",
]
_GROUP_FIX_DJANGO = [
    "  fix: run it once for all the values: filter(key__in=keys), and add the key to",
    '       the values() before annotate(): values("key", ...).annotate(...)',
]
_GROUP_LIMIT = "       (without the LIMIT: keep the first groups of each value)"
_COUNT_ZERO = "       (an item without rows has no group there: its count is 0)"
_COUNT_LIMIT = "       (cap each count at the LIMIT, as this statement does)"
# an aggregate run once per item (obj.reviews.count() in a loop): fetching
# rows with IN (...) is not the fix, one grouped query is
_AGGREGATE_FIX = [
    "  fix: compute it for every item in one query, grouped by the column the",
    "       statement filters on: select(Child.parent_id, func.count())",
    "       .group_by(Child.parent_id), or a correlated scalar subquery",
    "       (column_property) loaded with the parent query",
]
_AGGREGATE_FIX_DJANGO = [
    "  fix: compute it for every item in one query: annotate the query that",
    '       loads them, e.g. Parent.objects.annotate(n=Count("children")), or',
    '       Child.objects.filter(parent__in=ids).values("parent").annotate(n=Count("pk"))',
]
_AGGREGATE_ONCE_FIX = [
    "  fix: the same aggregate over the whole table: run it once, before the",
    "       loop, and reuse the result",
]
# the same count per day, per week, per price band; another aggregate below
_RANGE_FIX = [
    "  fix: count all the ranges in one query, one column for each, e.g.",
    "       select(*(func.count(case((condition, 1))) for condition in ranges)),",
    "       or group by the day when every range is a day",
]
_RANGE_FIX_DJANGO = [
    "  fix: count all the ranges in one query, e.g. Model.objects.aggregate(",
    '       a=Count("pk", filter=Q(...)), b=Count("pk", filter=Q(...))),',
    "       or group by the day when every range is a day",
]
_RANGE_VALUE_FIX = [
    "  fix: compute all the ranges in one query, one column for each, e.g.",
    "       select(*(func.{0}(case((condition, Model.value)){1}) for condition in ranges)),",
    "       or group by the day when every range is a day",
]
_RANGE_VALUE_FIX_DJANGO = [
    "  fix: compute all the ranges in one query, e.g. Model.objects.aggregate(",
    '       a={0}("value"{1}, filter=Q(...)), b={0}("value"{1}, filter=Q(...))),',
    "       or group by the day when every range is a day",
]
# the same for more than one plain aggregate: coalesce(sum(x), 0), or two of them
_RANGES_FIX = [
    "  fix: compute all the ranges in one query, with one set of columns for each",
    "       range: the columns of this statement, with the range as a condition",
    "       inside each aggregate instead of in the WHERE",
]
_SAME_FIX = [
    "  fix: every run asked for the same rows: run it once, before the loop, and",
    "       reuse the result. If the rows change in between, read all of them",
    "       first and write the changes together (a queue read in batches on",
    "       purpose is a case for pytest_queryguard.ignore())",
]
_AGGREGATES = ("count", "sum", "avg", "min", "max")
# coalesce(sum(total), 0), CAST(sum(total) AS INTEGER), round(avg(stars), 1)
_WRAPPED = re.compile(r"(?:(?:COALESCE|CAST|ROUND)\s*\(\s*)+", re.IGNORECASE)
_IN_LIST = "IN (...)"


def _aggregate(sql: str, wrapped: bool = False) -> str | None:
    """The aggregate that is the first column of a SELECT ("count" for
    COUNT(*)), as obj.children.count() runs; None for any other statement.
    ``wrapped``: also one inside coalesce(), CAST or round()."""
    start = skip_prefix(sql)
    if start is None or sql[start : start + 6].upper() != "SELECT":
        return None
    column = sql[start + 6 :].lstrip()
    if wrapped and (match := _WRAPPED.match(column)):
        column = column[match.end() :]
    name, paren, _ = column.partition("(")
    name = name.strip().lower()
    return name if paren and name in _AGGREGATES else None


# a parameter, with the cast SQLAlchemy writes for some PostgreSQL drivers
# ($1::INTEGER, NUMERIC(?, ?), app.mood, TIMESTAMP(?) WITH TIME ZONE), normalized,
# or in a CAST written by hand
_BIND = (
    rf"(?:{PARAMETER}"
    r"(?:::(?:\"?\w+\"?\.)?\"?\w+\"?(?: PRECISION| VARYING)?(?: ?\([?, ]+\))?"
    r"(?: WITH(?:OUT)? TIME ZONE)?(?:\[\])*)?"
    rf"|CAST\s*\(\s*{PARAMETER} AS [^()]+(?:\([?, ]+\)[^()]*)?\))"
)
# a statement whose only filter is one column against one parameter, as
# session.get() or a hand-written lookup in a loop runs: the fix can name it
_NAME = r"(?:\"?\w+\"?\.)?\"?\w+\"?"
_KEY = rf"\bWHERE\s+({_NAME})\s*=\s*{_BIND}\s*"
_ONE_KEY = re.compile(rf"{_KEY}(?:$|ORDER\s|LIMIT\s|OFFSET\s|FOR\s)", re.IGNORECASE)


# what follows it; a column can have the name of a keyword (ORDER BY k.offset)
_LIMIT = re.compile(rf"\b(?:LIMIT {_BIND}|FETCH (?:FIRST|NEXT)\b)", re.IGNORECASE)
# SQL Server's LIMIT, ahead of the columns
_TOP = re.compile(rf"SELECT (?:DISTINCT )?TOP ?\(?(?:\d|{_BIND})", re.IGNORECASE)
_OFFSET = re.compile(rf"\bOFFSET {_BIND}|\bLIMIT {_BIND} ?, ?", re.IGNORECASE)
_LOCKED = re.compile(r"\bFOR (?:UPDATE|SHARE|NO KEY|KEY)\b", re.IGNORECASE)
_ORDER = re.compile(
    rf"\bORDER BY (.*?)\s*(?:$|{_LIMIT.pattern}|{_OFFSET.pattern}|{_LOCKED.pattern})",
    re.IGNORECASE,
)
_PLAIN_ORDER = re.compile(
    rf"{_NAME}(?: (?:ASC|DESC))?(?: NULLS (?:FIRST|LAST))?", re.IGNORECASE
)
# a SELECT list that gives no column another name
_PLAIN_COLUMNS = re.compile(
    rf"SELECT (?:(?:{_NAME}|(?:\"?\w+\"?\.)?\*)(?:, ?| (?=FROM )))+FROM ", re.IGNORECASE
)
_ONE_TABLE = re.compile(rf" FROM {_NAME}(?: (?:AS )?\"?\w+\"?)? WHERE ", re.IGNORECASE)
# FROM ... WHERE a >= ? AND a < ?, or a > ?, and nothing else: no other parameter
# or condition, so each run reads one range of a column.
_RANGE = re.compile(
    r"SELECT (?:(?! FROM ).)+ FROM (?:(?! WHERE )[^()?%:$])+ WHERE "
    rf"\(?({_NAME}) (?:>=? {_BIND} AND \1 <=? {_BIND}|(?:[<>]=?|<>|!=) {_BIND})\)?",
    re.IGNORECASE,
)
_ONE_AGGREGATE = re.compile(
    rf"SELECT (?:(?:MIN|MAX|(COUNT|SUM|AVG))\((?(1)(DISTINCT )?){_NAME}\)|COUNT\(\*\))"
    r"(?: AS \S+)? FROM ",
    re.IGNORECASE,
)
_COUNT_ROWS = re.compile(r"SELECT COUNT\(\*\)", re.IGNORECASE)
_GROUPED = re.compile(
    rf"{_KEY}GROUP BY ({_NAME}(?:, ?{_NAME})*)(?=$|( HAVING )| ORDER BY | LIMIT )",
    re.IGNORECASE,
)
# WHERE a = ? AND b > ? AND c IS NULL, also in the parentheses Django writes
_CONDITION = (
    rf"(?:{_NAME}(?: ?(?:=|<>|!=|[<>]=?) ?| (?:NOT )?I?LIKE )(?:{_BIND}|{_NAME})"
    rf"|{_NAME} IS (?:NOT )?NULL|(?:NOT )?{_NAME})"
)
_CONDITIONS = rf"{_CONDITION}(?: AND {_CONDITION})+"
_ALL_OF = re.compile(
    rf" WHERE (?:{_CONDITIONS}|\({_CONDITIONS}\))(?=$| (?:ORDER|LIMIT|OFFSET|FETCH|FOR) )",
    re.IGNORECASE,
)


def _one_key(
    sql: str, changing: tuple[str, ...] | None, pattern: re.Pattern[str] = _ONE_KEY
) -> re.Match[str] | None:
    """``column = ?`` with the column as group 1: the statement's only filter
    (``pattern``), or one of several joined by AND. ``changing``
    (RepeatFinding.changing): only when its value alone differs between the runs;
    None, when that is not known, is enough for an only filter."""
    match = pattern.search(sql)
    name = "" if changing is None or len(changing) != 1 else changing[0]
    name = name.replace("`", '"')
    if match is None and name and pattern is _ONE_KEY and _ALL_OF.search(sql):
        key = re.compile(rf"(?<![\w.\"])({re.escape(name)}) ?= ?{_BIND}")
        found = list(key.finditer(sql))
        match = found[0] if len(found) == 1 else None
    if match is None or (changing is not None and match[1] != name):
        return None
    head, *rest = re.split(r" WHERE ", sql, flags=re.IGNORECASE)
    # in a subquery with a LIMIT, or numbered over all the rows: IN (...) would
    # give the LIMIT or the numbers of all the keys together
    if (
        match.end() <= len(head)  # in a JOIN ... ON
        or len(rest) != 1
        or head.count("(") != head.count(")")
        or re.search(r"\bOVER\b", head, re.IGNORECASE)
        or _TOP.match(head)
    ):
        return None
    return match


def _group_fix(
    sql: str, changing: tuple[str, ...] | None, django: bool
) -> list[str] | None:
    """The fix for ``WHERE author_id = ? GROUP BY status``: a group of each key."""
    match = _one_key(sql, changing, _GROUPED)
    if match is None or any(
        _same_column(name, match[1]) for name in match[2].split(",")
    ):
        return None
    if match[3] and changing is None:  # the value of the HAVING may be what differs
        return None
    fix = _GROUP_FIX_DJANGO if django else _GROUP_FIX
    return [*fix, _GROUP_LIMIT] if _LIMIT.search(sql, match.end()) else fix


def _differs_in_where(sql: str, changing: tuple[str, ...] | None) -> bool:
    """Whether the runs differ in the WHERE alone, not in a value of the SELECT
    list (``sum(x * ?)``)."""
    if changing is None:
        return re.search(_BIND, sql.upper().partition(" FROM ")[0]) is None
    return "?" not in changing


def _range_fix(sql: str, django: bool) -> list[str]:
    one = _ONE_AGGREGATE.match(sql)
    if one is None:
        return _RANGES_FIX
    if _COUNT_ROWS.match(sql):
        return _RANGE_FIX_DJANGO if django else _RANGE_FIX
    name = _aggregate(sql) or ""
    if django:
        more = ", distinct=True" if one[2] else ""
        return [s.format(name.capitalize(), more) for s in _RANGE_VALUE_FIX_DJANGO]
    more = ".distinct()" if one[2] else ""
    return [s.format(name, more) for s in _RANGE_VALUE_FIX]


def _limited_fix(
    sql: str, written: str, match: re.Match[str], django: bool
) -> list[str] | None:
    """The fix for ``WHERE key = ? ... LIMIT ?``; None for a unique key, whose one
    row the usual fix fetches. ``written``: the statement with its own quotes."""
    tail = match.end(1)
    column = match.group(1).replace('"', "")
    order = _ORDER.search(sql, tail)
    terms = [] if order is None else order.group(1).split(",")
    any_row = all(_same_column(term, column) for term in terms)
    if any_row and django:
        return None
    repeats = keys.repeats(sql, column, django)
    # a join can give several rows for a unique key
    alone = _ONE_TABLE.search(sql) is not None
    if repeats is False and (alone or any_row):
        return None
    if _LOCKED.search(sql, tail) or re.match(r"SELECT DISTINCT\b", sql, re.IGNORECASE):
        return _REPEAT_FIX_DJANGO if django else _REPEAT_FIX
    if any_row:
        return [
            *_REPEAT_FIX,
            f"       here: WHERE {column} IN (...) with every value, then match",
            f"       the rows on {column} and keep as many of each as you need; leave out",
            "       the LIMIT, which counts the rows of one value",
        ]
    offset = _OFFSET.search(sql, tail) is not None
    if repeats:
        if offset:
            more = "n > offset and n <= offset + limit instead of n = 1"
        else:
            more = "n = 1 is for LIMIT 1: n <= 5 for LIMIT 5"
        return [
            *(_FIRST_ROWS_FIX_DJANGO if django else _FIRST_ROWS_FIX),
            f"       (here the key is {column}; needs window functions, as in",
            "       PostgreSQL, SQLite 3.25, MySQL 8 and newer;",
            f"       {more})",
        ]
    assert order is not None
    # a name without its table can be one that the SELECT list gives, which a
    # window cannot sort by
    renamed = _PLAIN_COLUMNS.match(sql) is None
    plain = all(
        _PLAIN_ORDER.fullmatch(term.strip()) and not (renamed and "." not in term)
        for term in terms
    )
    key = written[slice(*match.span(1))]
    fix = _FIRST_ROWS_SQL.format(
        key=key,
        order=written[slice(*order.span(1))] if plain else "...",
        keep="rn > offset AND rn <= offset + limit" if offset else "rn <= 1",
    )
    return [*fix.splitlines(), *([_IF_UNIQUE.format(key)] if alone else [])]


def _same_column(term: str, column: str) -> bool:
    """Whether they may be one column: ``user_id`` and ``orders.user_id`` too."""
    one, other = (name.replace('"', "").split()[:1] for name in (term, column))
    if not one or not other:
        return False
    a, b = one[0].lower(), other[0].lower()
    return a == b or (
        ("." in a) != ("." in b) and a.rpartition(".")[2] == b.rpartition(".")[2]
    )


def _repeat_fix(
    sql: str, source: RepeatFinding | StatementEvent, constant: bool = False
) -> list[str]:
    """``sql``: the normalized statement of ``source``."""
    django = source.orm == ORM_DJANGO
    written = sql
    sql = sql.replace("`", '"')  # MySQL's quotes; string literals are "?" by now
    if _IN_LIST in sql:
        return _BATCHED_FIX
    changing = source.changing if isinstance(source, RepeatFinding) else None
    match = _one_key(sql, changing)
    column = None if match is None else match[1].replace('"', "")
    keep = []
    if match and match.re is not _ONE_KEY:
        keep = [f"       (the key is {column}: keep the other conditions of the WHERE)"]
    if _aggregate(sql, wrapped=True):
        # other parameters (JOIN ... ON, HAVING) make each run another question
        if " WHERE " not in sql.upper() and (constant or not re.search(_BIND, sql)):
            return _AGGREGATE_ONCE_FIX
        if _RANGE.fullmatch(sql) and _differs_in_where(sql, changing):
            return _range_fix(sql, django)
        if grouped := _group_fix(sql, changing, django):
            return grouped
        fix = [*(_AGGREGATE_FIX_DJANGO if django else _AGGREGATE_FIX), *keep]
        if not django and _aggregate(sql, wrapped=True) == "count":
            fix = [*fix, _COUNT_ZERO]
        if _COUNT_ROWS.match(sql) and re.search(
            r" FROM \(.*\bLIMIT\b", sql, re.IGNORECASE
        ):
            return [*fix, _COUNT_LIMIT]
        return fix
    if django and source.through:
        return _through_fix(source.through, source.through_lookup)
    if grouped := _group_fix(sql, changing, django):
        return grouped
    if match and _LIMIT.search(sql, match.end(1)):
        limited = _limited_fix(sql, written, match, django)
        if limited is not None:
            general = limited in (_REPEAT_FIX, _REPEAT_FIX_DJANGO)
            return limited if general else [*limited, *keep]
    if django:
        return [
            *_REPEAT_FIX_DJANGO,
            *(keep or ([f"       here the key is {column}"] if column else [])),
        ]
    if column is None:
        return _REPEAT_FIX
    return [
        *_REPEAT_FIX,
        f"       here: WHERE {column} IN (...) with every value, then match",
        f"       the rows on {column}",
        *keep,
    ]


def _through_fix(through: str, lookup: tuple[str, str] | None) -> list[str]:
    """A filtered or chained queryset of a related manager per item: a plain
    prefetch_related() cannot serve it, a Prefetch object with that queryset
    can, on the query that loads the parents (``lookup``: its class and the
    lookup there), or one query for all the parents."""
    root, name = lookup or (through.partition(".")[0], through.rpartition(".")[2])
    return [
        f"  fix: it queries {through} with a filter or other options for each",
        "       item, which prefetch_related() alone cannot serve: prefetch that",
        f"       queryset with the parents, e.g. {root}.objects.prefetch_related(",
        f'       Prefetch("{name}", queryset=..., to_attr="...")), or query the',
        "       rows of every item at once",
    ]


def _django(finding: Detection) -> bool:
    return finding.orm == ORM_DJANGO


def _scopes(finding: Detection, *names: str) -> str:
    """ " across 3 different Sessions" for a count of a whole test that spans
    several scopes, " in one Session" for the count of one, else nothing.

    ``names``: what one scope is for SQLAlchemy."""
    if _django(finding):
        names = ("request", "database connection")
    if finding.scopes > 1:
        plural = " or ".join(f"{name}s" for name in names)
        return f" across {finding.scopes} different {plural}"
    return f" in one {' or '.join(names)}" if finding.scoped else ""


def _scope_hint(finding: Detection) -> list[str]:
    """The note for a count that adds up several Sessions, which may be requests."""
    if finding.scopes <= 1:
        return []
    if _django(finding):
        return [
            "  note: if each belongs to a separate request or thread, this is not a",
            "  loop; set queryguard_scope = session to count each request (and,",
            "  outside a request, each database connection) on its own",
            "  (QueryLog.assert_no_nplusone: scope='session')",
        ]
    return [
        "  note: if each belongs to a separate request or unit of work, this is not a",
        "  loop; set queryguard_scope = session to count each Session on its",
        "  own (QueryLog.assert_no_nplusone: scope='session')",
    ]


_root: Path | None = None


def swap_root(new: Path | None) -> Path | None:
    """Set the directory paths are shown relative to; return the previous one.

    The plugin sets pytest's rootdir for the session, so messages built
    outside the plugin's own hooks (``QueryLog.assert_no_nplusone()``) show
    the same paths. Without it, they are relative to the working directory.
    """
    global _root
    old, _root = _root, new
    return old


def display_root() -> Path:
    return _root if _root is not None else Path.cwd()


def _display_path(filename: str, cwd: Path | None) -> str:
    base = cwd if cwd is not None else Path.cwd()
    path = Path(filename)
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return filename


def shown_path(path: Path, root: Path | None) -> str:
    """A path for the terminal: relative to the root when inside it, as in findings."""
    return _display_path(os.path.normpath(path), root)


def path_error(exc: Exception, path: Path, root: Path | None) -> str:
    """The text of an error about ``path``, with the path as ``shown_path()`` prints it."""
    # the messages are built with f"{path}", so this is the spelling to replace
    return str(exc).replace(str(path), shown_path(path, root))


def _location(site: CallSite, cwd: Path | None) -> str:
    return f"{_display_path(site.filename, cwd)}:{site.lineno} in {site.function}"


def _stack(site: CallSite | None, cwd: Path | None) -> Stack:
    """The callers of ``site`` as (file, line, function), innermost first."""
    if site is None:
        return ()
    return tuple(
        (_display_path(c.filename, cwd), c.lineno, c.function) for c in site.callers
    )


def _first_at(site: CallSite | None, stack: Stack, cwd: Path | None) -> list[str]:
    """The ``first at`` line, and a ``called from`` line for each caller."""
    where = "<unknown location>" if site is None else _location(site, cwd)
    return [
        f"  first at {where}",
        *(f"    called from {file}:{line} in {func}" for file, line, func in stack),
    ]


def kind_line(kind: str, label: str) -> str:
    """The line that names a finding the way ignore patterns and the baseline do."""
    return f"  kind: {kind}  label: {label}"


def docs_line(kind: str) -> str:
    """The line with the documentation of a finding kind, after its kind line."""
    return f"  docs: {docs_url(kind)}"


def _kind_label(detection: Detection) -> tuple[str, str]:
    if isinstance(detection, RelationshipFinding):
        return KIND_RELATIONSHIP, detection.relationship
    if isinstance(detection, ColumnLoadFinding):
        return KIND_COLUMN_LOAD, detection.label
    if isinstance(detection, WriteLoopFinding):
        return KIND_WRITE_LOOP, detection.sql
    return KIND_REPEAT, detection.sql


def _statement_line(detection: Detection) -> str:
    """The normalized statement, which is the label of a repeat or a write loop.

    The kind goes in front of it instead of on a line of its own. A statement
    longer than the report's limit is cut and ends with ``*`` instead of
    ``...``, so that the label as printed is still a pattern that matches it.
    """
    kind, label = _kind_label(detection)
    if len(label) > _SQL_LIMIT:
        label = label[:_SQL_LIMIT] + "*"
    return kind_line(kind, label)


def _loader(scalar: bool) -> str:
    return "joinedload" if scalar else "selectinload"


def loader_query(root: str, path: Sequence[tuple[str, bool]]) -> str:
    """``select(root).options(...)`` loading each ``(label, scalar)`` step.

    ``joinedload`` for a many-to-one or one-to-one step, ``selectinload`` for
    a collection; the fix line of a ``relationship-load`` finding, also used
    by the static check (``pytest_queryguard.lint``).
    """
    steps = ".".join(f"{_loader(scalar)}({label})" for label, scalar in path)
    return f"select({root}).options({steps})"


def loader_steps(finding: RelationshipFinding) -> list[tuple[str, str]]:
    """The loader option as (loader, relationship) steps from the parent query.

    Through the chain that loaded the parents when it is known, else the
    relationship alone.
    """
    path = finding.parent_path if finding.parent_root else ()
    steps = [(_loader(scalar), label) for label, scalar in path]
    return [*steps, (_loader(finding.scalar), finding.relationship)]


def loader_option(finding: RelationshipFinding) -> str:
    """``joinedload(Order.customer).joinedload(Customer.country)`` for a finding."""
    return ".".join(f"{loader}({label})" for loader, label in loader_steps(finding))


def _parent_query_lines(finding: RelationshipFinding) -> list[str]:
    """The parent query with the loader, through the chain that loaded the parents.

    Without a known chain, the query of the relationship's own class.
    """
    owner = finding.relationship.partition(".")[0]
    base = finding.parent_base
    if base is None:
        root = finding.parent_root or owner
        return [f"       select({root}).options({loader_option(finding)})"]
    # an option for a relationship of a subclass does nothing on a query of the
    # base class, unless that query loads the subclass
    return [
        f"       select({base}).options(selectin_polymorphic({base}, [{owner}]),",
        f"           {loader_option(finding)})",
    ]


def django_lookup(finding: RelationshipFinding) -> tuple[str, str, str]:
    """(query class, method, lookup) of the Django fix of a relationship-load.

    ``select_related`` when every step from the parent query is single-valued,
    else ``prefetch_related``; the lookup joins the steps with ``__``.
    """
    owner, _, name = finding.relationship.partition(".")
    path = finding.parent_path if finding.parent_root else ()
    steps = [(label.partition(".")[2], scalar) for label, scalar in path]
    steps.append((name, finding.scalar))
    return finding.parent_root or owner, *_django_method_lookup(steps)


def _django_method_lookup(steps: Sequence[tuple[str, bool]]) -> tuple[str, str]:
    """(method, lookup) loading the ``(name, scalar)`` steps from a query."""
    single = all(scalar for _, scalar in steps)
    method = "select_related" if single else "prefetch_related"
    return method, "__".join(step for step, _ in steps)


def django_loader_query(
    root: str,
    path: Sequence[tuple[str, bool]],
    manager: str = "objects",
    lookups: Sequence[str] = (),
) -> str:
    """``Root.objects.select_related("a__b")`` loading each ``(label, scalar)`` step.

    The Django fix of the static check (``pytest_queryguard.lint``), as the
    plugin writes it: ``prefetch_related`` when a step is to-many.
    ``manager``: the manager the query starts from. ``lookups``: the steps
    as select_related() names them (the query name of a reverse one-to-one),
    when they differ from the attributes of the labels.
    """
    steps = [(label.partition(".")[2], scalar) for label, scalar in path]
    method, lookup = _django_method_lookup(steps)
    if method == "select_related" and len(lookups) == len(steps):
        lookup = "__".join(lookups)
    return f'{root}.{manager}.{method}("{lookup}")'


def _django_relationship_fix(finding: RelationshipFinding) -> list[str]:
    root, method, lookup = django_lookup(finding)
    owner, _, name = finding.relationship.partition(".")
    lines = [
        "  fix: load it with the parent query, e.g.",
        f'       {root}.objects.{method}("{lookup}")',
    ]
    if method == "select_related":
        lines.append(
            "       or, on Django 6.1+, .fetch_mode(models.FETCH_PEERS) on that query"
        )
    elif finding.sample_sql is not None and finding.query_name:
        # obj.children.count() per item: one COUNT ... GROUP BY with the parents
        function = aggregate = _aggregate(finding.sample_sql)
        text = finding.sample_sql.upper()
        # COUNT(column) leaves NULLs out, DISTINCT repeated values: other numbers
        if "DISTINCT" in text or (function == "count" and "COUNT(*)" not in text):
            function = None
        if function == "count" and not finding.parent_path:
            lines.append(
                f"       or count them with it: {root}.objects.annotate("
                f'n=Count("{finding.query_name}"))'
            )
        elif function is not None and function != "count":
            # aggregate(Sum("views")): a prefetch does not serve it
            return [
                "  fix: compute it for every item in one query, e.g.",
                (
                    f"       {owner}.objects.annotate("
                    f'n={function.capitalize()}("{finding.query_name}__<field>"))'
                ),
            ]
        elif aggregate is None and _aggregate(finding.sample_sql, wrapped=True):
            # aggregate(Coalesce(Sum("views"), 0)): the default is not in the hint
            return _AGGREGATE_FIX_DJANGO
    if finding.nested:
        lines += [
            "       that loads one level, and these are the levels of a tree: name each",
            f'       level, e.g. {owner}.objects.{method}("{name}__{name}"),',
            "       or read the rows of the tree in one query and link them by their",
            "       parent id",
        ]
    return lines


def _nested_fix(relationship: str) -> list[str]:
    return [
        "       that loads one level, and these are the levels of a tree: use",
        f"       selectinload({relationship}, recursion_depth=-1), one query",
        "       per level, or read the tree in one query with a recursive cte()",
    ]


def _relationship_block(
    finding: RelationshipFinding, stack: Stack, cwd: Path | None
) -> list[str]:
    lines = [
        (
            f"  {finding.relationship} was lazy-loaded {finding.count} times"
            f"{_scopes(finding, 'Session')}"
        ),
        *_first_at(finding.first, stack, cwd),
    ]
    if finding.parent_site is not None:
        others = finding.other_parent_sites
        more = ""
        if others:
            more = f" and {others} other place{'s' if others > 1 else ''}"
        lines.append(f"  parents loaded at {_location(finding.parent_site, cwd)}{more}")
    kind, label = _kind_label(finding)
    lines.extend((kind_line(kind, label), docs_line(kind)))
    if finding.sample_sql is not None:
        lines.append(f"  sql: {_truncate(finding.sample_sql)}")
    if _django(finding):
        return [*lines, *_scope_hint(finding), *_django_relationship_fix(finding)]
    return [
        *lines,
        *_scope_hint(finding),
        "  fix: load it with the parent query, e.g.",
        *_parent_query_lines(finding),
        *(_nested_fix(finding.relationship) if finding.nested else []),
    ]


def _block(finding: Detection, stack: Stack, cwd: Path | None) -> list[str]:
    if isinstance(finding, RelationshipFinding):
        return _relationship_block(finding, stack, cwd)
    if isinstance(finding, ColumnLoadFinding):
        return _column_block(finding, stack, cwd)
    if isinstance(finding, WriteLoopFinding):
        return _write_block(finding, stack, cwd)
    how = " with different parameters" if finding.varying else ""
    if finding.same:
        how = " with the same parameters"
    where = _scopes(finding, "Session", "connection checkout")
    fix = _SAME_FIX
    if not finding.same:
        fix = _repeat_fix(finding.sql, finding, finding.constant)
    return [
        f"  the same statement ran {finding.count} times{how}{where}",
        *_first_at(finding.first, stack, cwd),
        _statement_line(finding),
        docs_line(KIND_REPEAT),
        *_scope_hint(finding),
        *fix,
    ]


_WRITE_FIX = {
    "INSERT": [
        "  fix: write the rows together: session.add_all(rows) and one flush, or",
        "       session.execute(insert(Model), [{...}, {...}]) for a bulk insert",
    ],
    "UPDATE": [
        "  fix: update the rows together, as a bulk UPDATE by primary key:",
        "       session.execute(update(Model), rows), each row a dict with the primary key",
        "       and the new values, or with one UPDATE ... WHERE id IN (...)",
    ],
    "DELETE": [
        "  fix: delete the rows together: one DELETE ... WHERE id IN (...)",
    ],
}


# add_all() is a plain INSERT: no ON CONFLICT, no rows of a SELECT
_WRITE_MANY_FIX = [
    "  fix: send all the rows in one call of the same statement, with a list of",
    "       parameters, as for a bulk insert:",
    "       session.execute(statement, [{...}, {...}])",
]
_WRITE_MANY_FIX_DJANGO = [
    "  fix: write the rows together: Model.objects.bulk_create(rows) with",
    "       update_conflicts=True or ignore_conflicts=True, or for raw SQL",
    "       cursor.executemany(statement, rows)",
]
_RETURNING = [
    "       (in raw SQL a list of parameters does not give the rows of RETURNING: for",
    "       them, write all the rows in one statement, VALUES (...), (...))",
]
_INSERT_SELECT_FIX = [
    "  fix: one INSERT ... SELECT for all the values: WHERE column IN (...) in its",
    "       SELECT",
]
# the rows of one key, or its group: the key is the only parameter
_INSERT_SELECT = re.compile(
    rf"INSERT INTO {_NAME} ?(?:\([^()]*\) )?SELECT (?!DISTINCT\b)(?:(?:(?! FROM )[^()?%:$])+"
    rf"|(?P<sum>(?:(?! FROM |\bOVER\b)[^?%:$])+)) FROM {_NAME} {_KEY}(?(sum)GROUP BY \2)",
    re.IGNORECASE,
)
_NOT_PLAIN_INSERT = re.compile(
    r"\bON (?:CONFLICT|DUPLICATE KEY)\b|^INSERT (?:OR )?(?:IGNORE|REPLACE)\b|\bSELECT\b",
    re.IGNORECASE,
)


def _write_fix(sql: str, verb: str, django: bool) -> list[str]:
    """``sql``: the normalized statement."""
    fixes = _WRITE_FIX_DJANGO if django else _WRITE_FIX
    if verb in fixes and not (verb == "INSERT" and _NOT_PLAIN_INSERT.search(sql)):
        return fixes[verb]
    if _INSERT_SELECT.fullmatch(sql.replace("`", '"')):
        return _INSERT_SELECT_FIX
    many = _WRITE_MANY_FIX_DJANGO if django else _WRITE_MANY_FIX
    return [*many, *_RETURNING] if " RETURNING " in sql.upper() else many


_WRITE_FIX_DJANGO = {
    "INSERT": [
        "  fix: write the rows together: Model.objects.bulk_create(rows)",
        "       (not for a model with multi-table inheritance)",
    ],
    "UPDATE": [
        "  fix: update the rows together: Model.objects.bulk_update(rows, fields),",
        "       or one queryset.update(...) when every row gets the same values",
    ],
    "DELETE": [
        "  fix: delete the rows together: Model.objects.filter(pk__in=ids).delete()",
    ],
}


def _write_block(
    finding: WriteLoopFinding, stack: Stack, cwd: Path | None
) -> list[str]:
    return [
        (
            f"  the same {finding.verb} ran {finding.count} times, one row at a "
            f"time{_scopes(finding, 'Session', 'connection checkout')}"
        ),
        *_first_at(finding.first, stack, cwd),
        _statement_line(finding),
        docs_line(KIND_WRITE_LOOP),
        *_scope_hint(finding),
        *_write_fix(finding.sql, finding.verb, _django(finding)),
    ]


def _column_block(
    finding: ColumnLoadFinding, stack: Stack, cwd: Path | None
) -> list[str]:
    owner = finding.owner
    count = (
        f"{finding.count} times for {finding.instances} instances"
        f"{_scopes(finding, 'Session')}"
    )
    names = ", ".join(finding.attributes)
    if finding.cause == CAUSE_DEFERRED and _django(finding):
        head = f"  {owner}.{names} was loaded on its own {count} (deferred field)"
        quoted = ", ".join(f'"{name}"' for name in finding.attributes)
        fix = [
            f"  fix: load it with the query: leave {quoted} out of .defer(), or add",
            "       it to .only()",
        ]
    elif finding.cause == CAUSE_DEFERRED:
        head = f"  {owner}.{names} was loaded on its own {count} (deferred column)"
        undefer = ", ".join(f"undefer({owner}.{name})" for name in finding.attributes)
        fix = [
            "  fix: load it with the query, e.g.",
            f"       select({owner}).options({undefer})",
            (
                "       or remove defer(), load_only() or deferred() if it is "
                "usually needed"
            ),
        ]
    elif finding.cause == CAUSE_POLYMORPHIC:
        base = finding.base or owner
        head = (
            f"  {owner} loaded its subclass columns on its own {count} "
            f"(a query of the base class {base} leaves them out)"
        )
        if base == owner:  # class Person(accounts.Person): which is which?
            fix = [
                "  fix: load the subclass columns with the query, with",
                "       selectin_polymorphic() or with_polymorphic()",
            ]
        elif finding.single_table:
            # the columns are in the base's table: select them with it
            fix = [
                "  fix: select the subclass columns with the query, e.g.",
                f"       select(with_polymorphic({base}, [{owner}]))",
                f'       or set polymorphic_load="inline" in the __mapper_args__ of {owner}',
            ]
        else:
            fix = [
                "  fix: load the subclass columns with the query, e.g.",
                f"       select({base}).options(selectin_polymorphic({base}, [{owner}]))",
                "       or select(with_polymorphic(...)), or set",
                f'       polymorphic_load="selectin" in the __mapper_args__ of {owner}',
            ]
    elif finding.cause == CAUSE_REFRESH:
        head = f"  {owner} was reloaded with session.refresh() {count}"
        options = ", ".join(
            f"{_loader(scalar)}({label})" for label, scalar in finding.relationships
        )
        key = finding.primary_key
        if options:
            fix = [
                "  fix: it loads relationships of one instance at a time: load them with",
                "       the query that loads the instances, e.g.",
                f"       select({owner}).options({options})",
            ]
        elif key is None:
            fix = [
                "  fix: reload them with one query of all their rows, with",
                "       .execution_options(populate_existing=True)",
            ]
        else:
            fix = [
                "  fix: reload them with one query, e.g.",
                (
                    f"       select({owner}).where({owner}.{key}.in_(ids))"
                    ".execution_options(populate_existing=True)"
                ),
            ]
    elif finding.cause == CAUSE_UNLOADED:
        head = (
            f"  {owner} loaded columns on their own {count} (deferred or expired: "
            "the query that loaded the instances left them out, or expire() "
            "named them)"
        )
        fix = [
            "  fix: select the columns in the statement or subquery the instances",
            "       were loaded from, or do not expire() them before they are read",
        ]
        updated = [] if _django(finding) else keys.set_by_update(finding.sample_sql)
        if updated:
            fix += [
                f"       if each row was updated first: the database sets {', '.join(updated)} in",
                "       the UPDATE. Let the UPDATE return it, with",
                (
                    '       __mapper_args__ = {"eager_defaults": True} on '
                    f"{keys.base_class(owner) or 'its base class'}, or on"
                ),
                "       MySQL and MariaDB set the value in Python (onupdate=a function)",
            ]
    else:
        head = (
            f"  {owner} had its columns reloaded {count}, "
            "after commit(), expire() or expire_all()"
        )
        fix = [
            (
                "  fix: create the Session with expire_on_commit=False, "
                "or load the instances again with one query"
            ),
        ]
    kind, label = _kind_label(finding)
    lines = [
        head,
        *_first_at(finding.first, stack, cwd),
        kind_line(kind, label),
        docs_line(kind),
    ]
    if finding.sample_sql is not None:
        lines.append(f"  sql: {_truncate(finding.sample_sql)}")
    return [*lines, *_scope_hint(finding), *fix]


def make_finding(detection: Detection, *, cwd: Path | None = None) -> Finding:
    """The finding for one detector result, its message rendered for ``cwd``."""
    site = detection.first
    stack = _stack(site, cwd)
    kind, label = _kind_label(detection)
    return Finding(
        kind=kind,
        label=label,
        file=None if site is None else _display_path(site.filename, cwd),
        function=None if site is None else site.function,
        message="\n".join(_block(detection, stack, cwd)),
        line=None if site is None else site.lineno,
        count=detection.count,
        stack=stack,
        # a repetition that test code drives is the test code's (detectors._driven)
        test_code=detection.driven,
        parents=_parents(detection, cwd),
    )


def _parents(detection: Detection, cwd: Path | None) -> tuple[str, int] | None:
    if not isinstance(detection, RelationshipFinding):
        return None
    site = detection.parent_site
    if site is None or detection.other_parent_sites:
        return None
    return _display_path(site.filename, cwd), site.lineno


def make_findings(
    detections: Iterable[Detection], *, cwd: Path | None = None
) -> list[Finding]:
    return [make_finding(d, cwd=cwd) for d in detections]


def format_strict(finding: Finding, parents: int, *, patch: bool = False) -> str:
    """The text of the exception queryguard_strict raises at the access.

    With ``patch`` (queryguard_show_patch), the finding's fix follows it.
    """
    return "\n".join(
        [
            (
                f"queryguard strict: {finding.label} was lazy-loaded for {parents} "
                "parents loaded at the same line; this access is the N+1"
            ),
            "",
            finding.message,
            *(patch_lines(finding.fix) if patch and finding.fix is not None else ()),
            "",
            "  (queryguard_strict raises at the lazy load instead of at the end of the",
            "  test; a queryguard_ignore marker or pattern, an ignore() block or a",
            "  baseline entry lets it pass, as for the report)",
        ]
    )


_UNUSED_KINDS = (KIND_UNUSED_EAGER_LOAD, KIND_UNUSED_COLUMNS)


def format_findings(
    findings: Sequence[Finding | Detection],
    *,
    cwd: Path | None = None,
    patches: bool = False,
    where: str | None = None,
) -> str:
    """The N+1 report; detector results are turned into findings first.

    With ``patches``, each finding that has a fix is followed by its diff;
    ``where`` is the set-up that made them, named in the first line.
    """
    made = [f if isinstance(f, Finding) else make_finding(f, cwd=cwd) for f in findings]
    if made and all(f.kind == KIND_UNUSED_EAGER_LOAD for f in made):
        lines = ["queryguard: unused eager load detected (experimental)"]
    elif made and all(f.kind == KIND_UNUSED_COLUMNS for f in made):
        lines = ["queryguard: unused columns detected (experimental)"]
    elif made and all(f.kind in _UNUSED_KINDS for f in made):
        lines = ["queryguard: unused eager loads and columns detected (experimental)"]
    elif made and all(f.kind == KIND_QUERYSET_LEN for f in made):
        lines = ["queryguard: queryset loaded only to count it (experimental)"]
    elif made and all(f.kind == KIND_CARTESIAN_LOAD for f in made):
        lines = ["queryguard: cartesian join detected"]
    elif made and all(f.kind == KIND_SYNC_IN_ASYNC for f in made):
        lines = ["queryguard: sync database call in async code detected"]
    else:
        lines = ["queryguard: N+1 detected"]
    if where is not None:
        lines[0] += f" in {where}"
    lines.extend(_same_rows(made))
    for finding in made:
        lines.append("")
        lines.append(finding.message)
        if patches and finding.fix is not None:
            lines.extend(patch_lines(finding.fix))
    return "\n".join(lines)


def _same_rows(findings: Sequence[Finding]) -> list[str]:
    """A note for each set of two or more relationship loads whose parents
    were all loaded at one query line, the same for each: usually one loop
    over its rows (``order.event``, ``order.event.organizer``). Each is
    reported on its own, often with a small count; together they are what
    that query costs, and one change to it fixes them all.

    Only the total is given, not a cost per row: a count is of the loads
    that ran, which the identity map and shared parents make fewer than the
    rows.
    """
    groups: dict[tuple[str, int], list[Finding]] = {}
    for finding in findings:
        if finding.kind == KIND_RELATIONSHIP and finding.parents is not None:
            groups.setdefault(finding.parents, []).append(finding)
    lines = []
    for (file, line), group in groups.items():
        if len(group) < 2:
            continue
        total = sum(f.count for f in group)
        lines += [
            "",
            f"  {len(group)} relationship loads below have their parents from one query,",
            f"  at {file}:{line}: {', '.join(f.label for f in group)}",
            f"  together {total} queries; one change to that query can load them all",
        ]
    return lines


def patch_lines(fix: SourceFix) -> list[str]:
    """The patch of a finding for the report, indented under it."""
    return [
        (
            "  patch (git apply from the rootdir; --queryguard-write-patch=PATH "
            "writes them all):"
        ),
        *(f"    {line}" for line in fix.diff.splitlines()),
    ]


def _truncate(sql: str) -> str:
    sql = " ".join(sql.split())
    if len(sql) > _SQL_LIMIT:
        return sql[:_SQL_LIMIT] + "..."
    return sql


def format_truncation(max_events: int) -> str:
    """The note for a test that ran more statements than the plugin stores."""
    return (
        f"queryguard: only the first {max_events} statements and relationship "
        "loads of this test were stored (queryguard_max_events); the counts "
        "above are lower bounds"
    )


def format_duration(seconds: float) -> str:
    """A duration for a report: ``37 us`` below a millisecond, ``0.4 ms`` below a
    second, ``1.25 s`` above."""
    if seconds >= 1:
        return f"{seconds:.2f} s"
    if seconds >= 0.001:
        return f"{seconds * 1000:.1f} ms"
    return f"{seconds * 1_000_000:.0f} us"


def _timing_lines(
    statements: list[StatementEvent],
    db_time: float | None,
    cwd: Path | None,
    top: int,
) -> list[str]:
    """Total database time and the slowest statements; empty without timings."""
    timed = [s for s in statements if s.duration is not None]
    if not timed:
        return []
    total = db_time if db_time is not None else sum(s.duration or 0.0 for s in timed)
    lines = [f"  database time: {format_duration(total)}", "  slowest:"]
    for stmt in sorted(timed, key=lambda s: s.duration or 0.0, reverse=True)[:top]:
        line = f"    {format_duration(stmt.duration or 0.0):>9}  {_truncate(stmt.sql)}"
        if stmt.callsite is not None:
            line += f"  ({_location(stmt.callsite, cwd)})"
        lines.append(line)
    return lines


def _run_key(stmt: StatementEvent) -> tuple[str, str | None, int | None]:
    site = stmt.callsite
    return (
        normalize(stmt.sql),
        None if site is None else site.filename,
        None if site is None else site.lineno,
    )


def _statement_lines(
    statements: Sequence[StatementEvent], cwd: Path | None
) -> list[str]:
    """One numbered line per statement; consecutive runs of one statement from
    one line, the shape of an N+1, are one line with their range and count."""
    lines: list[str] = []
    number = 1
    for _, run in itertools.groupby(statements, key=_run_key):
        group = list(run)
        stmt = group[0]
        if len(group) == 1:
            line = f"  {number}. {_truncate(stmt.sql)}"
        else:
            # the text as run when every run sent the same; with values
            # formatted into the SQL, the shape they share
            same = all(other.sql == stmt.sql for other in group)
            sql = stmt.sql if same else normalize(stmt.sql)
            last = number + len(group) - 1
            line = f"  {number}-{last}. {_truncate(sql)}"
        if stmt.callsite is not None:
            line += f"  ({_location(stmt.callsite, cwd)})"
        if len(group) > 1:
            line += f"  x{len(group)}"
        lines.append(line)
        number += len(group)
    return lines


def format_budget(
    limit: int,
    statements: list[StatementEvent],
    *,
    cwd: Path | None = None,
    total: int | None = None,
    db_time: float | None = None,
    source: str | None = None,
    exact: bool = False,
) -> str:
    """The budget failure; ``total`` is the real count when not all are stored.

    ``db_time`` is the real database time when not all statements are stored;
    ``source`` says where the limit comes from when it is not a marker;
    ``exact`` is for a budget that fewer statements fail too.
    """
    shown = len(statements)
    got = shown if total is None else total
    noun = "query" if limit == 1 else "queries"
    bound = "exactly" if exact else "at most"
    lines = [f"queryguard: expected {bound} {limit} {noun}, got {got}"]
    if source is not None:
        lines.append(f"  (the limit is {source})")
    if got:  # an exact budget fails with none too
        lines.append("")
    lines.extend(_statement_lines(statements, cwd))
    if total is not None and total > shown:
        lines.append(
            f"  ... and {total - shown} more, not stored (queryguard_max_events)"
        )
    timing = _timing_lines(statements, db_time, cwd, top=3)
    if timing:
        lines.append("")
        lines.extend(timing)
    return "\n".join(lines)


def format_time_budget(
    limit: float,
    statements: list[StatementEvent],
    *,
    cwd: Path | None = None,
    total: int | None = None,
    db_time: float | None = None,
) -> str:
    """The database-time budget failure, with the slowest statements."""
    got = len(statements) if total is None else total
    spent = (
        db_time if db_time is not None else sum(s.duration or 0.0 for s in statements)
    )
    noun = "statement" if got == 1 else "statements"
    lines = [
        (
            f"queryguard: database time {format_duration(spent)} exceeded the "
            f"budget of {format_duration(limit)} ({got} {noun})"
        ),
        "",
    ]
    lines.extend(_timing_lines(statements, spent, cwd, top=5))
    if total is not None and total > len(statements):
        missing = total - len(statements)
        lines.append(
            f"  ... {missing} more {'statement was' if missing == 1 else 'statements were'} not stored "
            "(queryguard_max_events), so the slowest list may be incomplete"
        )
    return "\n".join(lines)


_SLOW_SHOWN = 10  # statements listed in a per-statement time budget failure


def format_statement_time_budget(
    limit: float,
    statements: list[StatementEvent],
    *,
    cwd: Path | None = None,
    total: int | None = None,
    slowest: float | None = None,
) -> str:
    """The per-statement time budget failure, with the statements over it.

    ``statements`` are the stored ones; those that took more than ``limit``
    are listed, slowest first. ``total`` is the real count and ``slowest`` the
    real slowest time when not all statements are stored.
    """
    over = sorted(
        (s for s in statements if s.duration is not None and s.duration > limit),
        key=lambda s: s.duration or 0.0,
        reverse=True,
    )
    shown = len(statements)
    got = shown if total is None else total
    worst = max([slowest or 0.0, *(s.duration or 0.0 for s in over)])
    if got > shown:
        stored = "statement" if shown == 1 else "statements"
        counted = f"{len(over)} of the {shown} stored {stored}, {got} in all"
    else:
        counted = f"{len(over)} of {got} {'statement' if got == 1 else 'statements'}"
    lines = [
        (
            f"queryguard: a statement took {format_duration(worst)}, over the "
            f"budget of {format_duration(limit)} per statement ({counted})"
        ),
        "",
    ]
    if over:
        lines.append("  over the budget:")
    for stmt in over[:_SLOW_SHOWN]:
        line = f"    {format_duration(stmt.duration or 0.0):>9}  {_truncate(stmt.sql)}"
        if stmt.callsite is not None:
            line += f"  ({_location(stmt.callsite, cwd)})"
        lines.append(line)
    if len(over) > _SLOW_SHOWN:
        lines.append(f"    ... and {len(over) - _SLOW_SHOWN} more")
    if not over or worst > (over[0].duration or 0.0):
        lines.append(
            f"  the slowest one ({format_duration(worst)}) was not stored; raise "
            "queryguard_max_events to see it"
        )
    if got > shown:
        missing = got - shown
        lines.append(
            f"  ... {missing} more {'statement was' if missing == 1 else 'statements were'} not stored "
            "(queryguard_max_events), so the list may be incomplete"
        )
    return "\n".join(lines)


def _times(count: int) -> str:
    return "1 time" if count == 1 else f"{count} times"


def _growth_fix(event: StatementEvent, fix: str) -> list[str]:
    django = event.orm == ORM_DJANGO
    if fix == "relationship":
        name = event.relationship or ""
        model = name.partition(".")[0]
        if django:
            return [
                f"  fix: load {name} with the query that loads the {model} rows:",
                "       select_related() for a foreign key or one-to-one,",
                "       prefetch_related() for a to-many relationship",
            ]
        return [
            f"  fix: load {name} with the query that loads the {model} rows:",
            f"       .options(joinedload({name})) for a many-to-one,",
            f"       .options(selectinload({name})) for a collection",
        ]
    if fix == "write":
        return _write_fix(
            normalize(event.sql), write_verb(event.sql) or "INSERT", django
        )
    return _repeat_fix(normalize(event.sql), event)


def format_growth(
    counts: Mapping[int, int],
    grown: Sequence[tuple[StatementEvent, Mapping[int, int], str]],
    *,
    cwd: Path | None = None,
) -> str:
    """The failure of ``assert_queries_do_not_grow()``.

    ``counts`` is the number of statements per size, in ascending order;
    ``grown`` the statements that ran more often at a larger size, each with
    its count per size and the kind of fix (``relationship``, ``write`` or
    ``repeat``).
    """
    per_size = ", ".join(f"{count} at size {size}" for size, count in counts.items())
    sizes = list(counts)
    if any(counts[size] > counts[sizes[0]] for size in sizes[1:]):
        head = f"the number of statements grows with the size: {per_size}"
    else:
        head = (
            "a statement runs more often at a larger size "
            f"(statements in total: {per_size})"
        )
    lines = [f"queryguard: {head}"]
    for event, by_size, fix in grown:
        runs = ", ".join(
            f"{_times(count)} at size {size}" for size, count in by_size.items()
        )
        if event.relationship is not None and not event.column_load:
            runs += f" (loads {event.relationship})"
        site = event.callsite
        lines.extend(
            [
                "",
                f"  {_truncate(event.sql)}",
                f"  ran {runs}",
                *_first_at(site, _stack(site, cwd), cwd),
                *_growth_fix(event, fix),
            ]
        )
    lines.extend(["", f"  docs: {DOCS_URL}recipes-query-count-scaling.html"])
    return "\n".join(lines)


def format_empty_growth(sizes: Iterable[int], *, fail: bool) -> str:
    """``assert_queries_do_not_grow()`` when no statement ran at any size.

    ``fail``: the text of the failure (``allow_empty=False``), not of the
    warning that says how to make it one.
    """
    listed = ", ".join(str(size) for size in sizes)
    lines = [
        (
            f"queryguard: no SQL statement ran at any size ({listed}): "
            "there is nothing to compare"
        ),
        "",
        "  The code sent no statement (BEGIN, COMMIT or SAVEPOINT at most)",
        "  through SQLAlchemy or Django in this process, so a count that grows",
        "  with the rows would not show. Usually:",
        "  - a mock or a fake stands in for the database or the repository",
        "  - a cache answered, filled before the first size or shared by all",
        "  - the code talks to the database without SQLAlchemy or Django (a",
        "    DB-API connection of its own) or in another process",
        "  - fn returned a query that nothing ran: return its rows (.all())",
        "",
        "  Pass allow_empty=True when no statement is expected.",
    ]
    if not fail:
        lines.extend(
            [
                "  Pass allow_empty=False to fail the test instead of warning;",
                "  queryguard_empty_growth = fail or off sets it for every test.",
            ]
        )
    lines.extend(
        [
            "",
            f"  docs: {DOCS_URL}recipes-query-count-scaling.html#when-no-statement-runs",
        ]
    )
    return "\n".join(lines)


def _verification_line(verification: Verification) -> str:
    if verification.error is not None:
        return f"  hypopg: could not verify this index: {_truncate(verification.error)}"
    costs = ""
    before, after = verification.cost_before, verification.cost_after
    if before is not None and after is not None:
        costs = f"; estimated cost {before:.2f} -> {after:.2f}"
        if round(after, 2) >= round(before, 2):
            costs += " (no gain at the current table size)"
    if verification.used:
        return f"  hypopg: the planner uses it ({verification.scan}){costs}"
    return (
        "  hypopg: the planner would not use it for this statement, "
        f"even with sequential scans off{costs}"
    )


def _advice_lines(advice: Advice) -> list[str]:
    if advice.create_sql is None:
        return [f"  fix: no new index: {advice.skipped}"]
    lines = [f"  fix: {advice.create_sql}"]
    if advice.alembic is not None:
        first, *rest = advice.alembic.splitlines()
        lines.append(f"  alembic: {first}")
        lines.extend(f"  {line}" for line in rest)
    if advice.verification is not None:
        lines.append(_verification_line(advice.verification))
    return lines


def _scan_block(scan: ScanEvent, stack: Stack, cwd: Path | None) -> list[str]:
    issue = scan.issue
    table = table_label(issue)
    where = f"with {issue.kind}"
    if issue.advice is not None:
        fix = _advice_lines(issue.advice)
    elif issue.instead is not None:
        fix = [f"  fix: {issue.instead}"]
    elif issue.column is None:
        text = "add an index that matches this condition"
        if issue.expression:
            text += " (an expression index may be needed)"
        fix = [f"  fix: {text}"]
    else:
        fix = [f"  fix: CREATE INDEX ON {table} ({issue.column})"]
    condition = _truncate(issue.condition)
    if issue.index is not None:
        # An existing index is walked end to end: the table is not read in
        # full, and the filter cannot use that index.
        head = (
            f"  {table} scans the whole {issue.index}: the {issue.kind} "
            f"{condition} does not match the start of any index"
        )
    else:
        head = f"  {table} is read in full: {issue.node} {where} {condition}"
    return [
        head,
        *_first_at(scan.callsite, stack, cwd),
        kind_line(KIND_MISSING_INDEX, table),
        docs_line(KIND_MISSING_INDEX),
        f"  sql: {_truncate(scan.sql)}",
        *fix,
    ]


def _index_advice(issue: ScanIssue) -> IndexAdvice | None:
    advice = issue.advice
    if advice is None:
        return None
    verification = advice.verification
    return IndexAdvice(
        create_index=advice.create_sql,
        alembic=advice.alembic,
        columns=tuple(k.column + k.suffix for k in advice.keys),
        where=advice.where,
        skipped=advice.skipped,
        verified=None if verification is None else verification.used,
        cost_before=None if verification is None else verification.cost_before,
        cost_after=None if verification is None else verification.cost_after,
        size_bytes=None if verification is None else verification.size,
        verification_error=None if verification is None else verification.error,
    )


def make_index_finding(scan: ScanEvent, *, cwd: Path | None = None) -> Finding:
    """The finding for one missing-index scan, its message rendered for ``cwd``."""
    site = scan.callsite
    stack = _stack(site, cwd)
    return Finding(
        kind=KIND_MISSING_INDEX,
        label=table_label(scan.issue),
        file=None if site is None else _display_path(site.filename, cwd),
        function=None if site is None else site.function,
        message="\n".join(_scan_block(scan, stack, cwd)),
        line=None if site is None else site.lineno,
        advice=_index_advice(scan.issue),
        table=(scan.issue.schema, scan.issue.table),
        stack=stack,
    )


def format_index_findings(scans: list[ScanEvent], *, cwd: Path | None = None) -> str:
    lines = ["queryguard: missing index"]
    for scan in scans:
        lines.append("")
        lines.append(make_index_finding(scan, cwd=cwd).message)
    # A whole index walked is no sequential scan: say what the note is about.
    walked_only = all(scan.issue.index is not None for scan in scans)
    note = (
        "a whole-index scan is fine on a small lookup table:"
        if walked_only
        else "a sequential scan is fine on a small lookup table:"
    )
    lines.extend(["", f"  {note}", "  list it in queryguard_index_ignore_tables"])
    return "\n".join(lines)


def format_index_notes(
    notices: Iterable[str],
    errors: int,
    first_error: tuple[str, str] | None,
    partial_skipped: Sequence[Sequence[str]] = (),
) -> list[str]:
    """The session summary lines for statements the index check skipped."""
    lines = list(notices)
    if partial_skipped:
        count = len(partial_skipped)
        tables = ", ".join(sorted({t for tables in partial_skipped for t in tables}))
        noun, verb = ("statement", "it") if count == 1 else ("statements", "them")
        lines.append(
            f"{count} {noun} skipped: a partial index on {tables} may serve {verb}; "
            "the generic plan cannot tell"
        )
    if errors and first_error is not None:
        message, sql = first_error
        noun = "statement" if errors == 1 else "statements"
        lines.append(
            f"{errors} {noun} could not be explained; the first: {_truncate(message)}"
        )
        lines.append(f"  {_truncate(sql)}")
    return lines


def disabled_warning(error: BaseException, failure: Failure | None) -> str:
    """The QueryGuardInternalWarning text once a failure stopped measurement."""
    if isinstance(error, UnsupportedVersion):
        return f"pytest-queryguard disabled itself: {error}"
    where = f" ({failure.source})" if failure is not None else ""
    return (
        f"pytest-queryguard disabled itself after an internal error: {error!r}{where}"
    )


def format_failure(failure: Failure) -> list[str]:
    """The session summary for a plugin error that stopped the measurement."""
    if isinstance(failure.error, UnsupportedVersion):
        old = failure.error
        return [
            (
                f"pytest-queryguard needs {old.library} {old.needed} or newer; this "
                f"environment has {old.library} {old.found}."
            ),
            (
                "No test was checked for N+1 queries, budgets or missing indexes "
                f"through {old.library}."
            ),
            f"Upgrade {old.library}, or run without the plugin (-p no:queryguard).",
        ]
    lines = [
        f"pytest-queryguard stopped measuring after an error in the {failure.source}:",
        f"  {failure.summary}",
    ]
    if failure.raised_at is not None:
        lines.append(f"  raised at {failure.raised_at}")
    lines.extend(
        [
            "Your tests were not affected. Tests that ran after the error were not",
            "checked for N+1 queries, budgets or missing indexes. Please report it at",
            "https://github.com/MaciejZiel/pytest-queryguard/issues",
        ]
    )
    return lines


# Tests named in the summary section of the test code's findings.
_TEST_CODE_SHOWN = 5


def format_test_code_summary(left_out: Mapping[str, int]) -> list[str]:
    """The summary section for the findings of the test code that were left out.

    ``left_out`` maps a test's node id to the number of its findings left out.
    """
    findings = sum(left_out.values())
    noun = "finding" if findings == 1 else "findings"
    them = "it" if findings == 1 else "them"
    where = "test" if len(left_out) == 1 else "tests"
    lines = [
        (
            f"{findings} N+1 {noun} in test code left out ({len(left_out)} {where}): "
            "the loop is in a test module, conftest.py, a factory or a helper "
            "under tests/, not in the application."
        ),
        (
            f"To see {them}: pytest -o queryguard_test_code=warn, or set "
            "queryguard_test_code = warn (or fail) in the pytest configuration."
        ),
        f"Why: {DOCS_URL}how-detection-works.html#test-code",
    ]
    names = sorted(left_out)
    lines.extend(f"  {name}" for name in names[:_TEST_CODE_SHOWN])
    if len(names) > _TEST_CODE_SHOWN:
        lines.append(f"  and {len(names) - _TEST_CODE_SHOWN} more")
    return lines


def format_stale_ignores(
    patterns: Sequence[object],
    markers: Sequence[tuple[str, object, str]],
    blocks: Sequence[tuple[str, str]] = (),
) -> list[str]:
    """The session summary lines for ignores that matched no finding.

    ``markers`` are (test, rule, marker name): queryguard_ignore or its alias
    allow_nplusone, as the test spells it. ``blocks`` are ignore() blocks as
    ("file:line", "ignore('kind')").
    """
    lines: list[str] = []
    if patterns:
        lines.append("queryguard_ignore patterns that matched no finding in this run:")
        lines.extend(f"  {pattern}" for pattern in patterns)
    for marker in dict.fromkeys(name for _, _, name in markers):
        lines.append(f"{marker} marker patterns that matched no finding in their test:")
        lines.extend(
            f"  {nodeid}: {rule}" for nodeid, rule, name in markers if name == marker
        )
    if blocks:
        lines.append("ignore() blocks that left out no finding in this run:")
        lines.extend(f"  {where}: {text}" for where, text in blocks)
    if lines:
        lines.append("Remove them if the finding is fixed, or fix a mistyped pattern.")
    return lines


_STALE_BASELINE_SHOWN = 20


def format_baseline_update(
    path: str,
    before: frozenset[tuple[str, str, str | None, str | None]],
    after: frozenset[tuple[str, str, str | None, str | None]],
    narrowed: bool,
    kept: frozenset[tuple[str, str, str | None, str | None]],
) -> str:
    """The summary of a baseline update (``baseline.updated``) written to ``path``."""
    noun = "entry" if len(after) == 1 else "entries"
    text = (
        f"{path}: {len(after)} {noun} "
        f"({len(after - before)} added, {len(before - after)} removed)"
    )
    if narrowed and kept:
        reason = "its test did not run" if len(kept) == 1 else "their tests did not run"
        noun = "entry" if len(kept) == 1 else "entries"
        text += (
            f"\nthis run did not cover the whole suite: {len(kept)} {noun} kept "
            f"because {reason}"
        )
    elif narrowed:
        text += (
            "\nthis run did not cover the whole suite, but no entry belonged to "
            "a test that did not run"
        )
    return text


def format_stale_baseline(
    stale: Sequence[tuple[str, str, str | None, str | None]], path: str
) -> list[str]:
    """The session summary lines for baseline entries no finding matched."""
    if not stale:
        return []
    noun = "entry" if len(stale) == 1 else "entries"
    lines = [f"{len(stale)} baseline {noun} in {path} matched no finding in this run:"]
    for kind, label, file, function in stale[:_STALE_BASELINE_SHOWN]:
        where = "" if file is None else f" ({file}"
        if where and function is not None:
            where += f", {function}"
        where += ")" if where else ""
        lines.append(f"  {kind} {_truncate(label)}{where}")
    if len(stale) > _STALE_BASELINE_SHOWN:
        lines.append(f"  ... and {len(stale) - _STALE_BASELINE_SHOWN} more")
    lines.append(
        "They are fixed, or this run did not cover them. After a full run, "
        "prune them with --queryguard-update-baseline."
    )
    return lines
