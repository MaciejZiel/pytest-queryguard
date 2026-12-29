"""The baseline file: findings a project knows about and accepts for now.

A baseline lists the identities (``Finding.identity``: kind, label, file and
function) of findings that existed when it was written. A finding on the list
does not fail or warn; anything else is reported as usual. The file holds no
line numbers and no counts, so editing code above a finding or loading a few
more rows does not invalidate an entry.

Labels that carry SQL or a table name are kept and compared in a portable form
(``portable``): without schema qualifiers, identifier quotes, the placeholder
style of the driver and SQLAlchemy 2.0's column aliases, so one file matches
on SQLite and PostgreSQL, and on SQLAlchemy 2.0 and 2.1. The column list of a
SELECT is left out too (``SELECT ... FROM t WHERE ...``), so a migration that
adds a column to a table keeps its entries; two statements of one function
that differ only in their columns then share one identity, and one entry
accepts both. A file written before that, with the label as the finding has
it, reads into the same form (``parse`` applies ``portable`` to each entry).
"""

from __future__ import annotations

import difflib
import functools
import itertools
import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .fileio import atomic_write_text
from .findings import KIND_MISSING_INDEX, KIND_REPEAT, KIND_WRITE_LOOP, Finding
from .sqltext import MINUS_SIGN, QUOTED

SCHEMA_VERSION = 1

Identity = tuple[str, str, str | None, str | None]


# A PostgreSQL cast: ::INTEGER, ::DOUBLE PRECISION, ::NUMERIC(10, 2),
# ::TIMESTAMP WITHOUT TIME ZONE, ::VARCHAR[], ::shop.mood. Numbers are
# already "?" in a normalized statement.
_CAST_NAME = r'(?:"(?:[^"]|"")+"|[A-Za-z_]\w*)'
_ZONE = r"\s+(?:WITH|WITHOUT)\s+TIME\s+ZONE"
_CAST = (
    rf"\s*::\s*{_CAST_NAME}(?:\.{_CAST_NAME})*"
    r"(?:\s+(?:PRECISION|VARYING))?"
    r"(?:\s*\(\s*[\d?]+(?:\s*,\s*[\d?]+)*\s*\))?"
    rf"(?:{_ZONE})?"
    r"(?:\s*\[\s*\d*\s*\])*"
)
# What a driver writes for a bound parameter: pyformat, format, named and
# numeric (qmark, ?, is the form kept), with a PostgreSQL cast right after it.
_PARAMETER = re.compile(
    rf"(?:%\(\w+\)s|%s|(?<![:\w]):[A-Za-z_]\w*|\$\d+|\?)(?:{_CAST})?", re.IGNORECASE
)
# An IN list. A label written by 1.5.0 or older spells out a list of tuples, or
# one with a negative number, with the spacing of the statement.
_BOUND = r"(?:-\s*)?(?:%\(\w+\)s|%s|(?<![:\w]):[A-Za-z_]\w*|\?)"
_LISTED = (
    rf"(?:{_BOUND}(?:{_CAST})?"
    rf"|CAST\s*\(\s*{_BOUND}\s+AS\s[^()]*(?:\([^()]*\)[^()]*)?\))"
)
_LISTED_ROW = rf"\(\s*{_LISTED}(?:\s*,\s*{_LISTED})*\s*\)"
_IN_LISTED = re.compile(
    rf"\bIN\s*(?:{_LISTED_ROW}"
    rf"|\(\s*(?:VALUES\s*)?{_LISTED_ROW}(?:\s*,\s*{_LISTED_ROW})*\s*\))",
    re.IGNORECASE,
)
# One that the report cut short, with a "*" at the end to match the rest: whole
# items, then the start of one more. Nothing after the closing bracket.
_CUT_TYPE = r"[^()*]*(?:\([^()*]*(?:\)[^()*]*)?)?"
_CUT_BOUND = rf"(?:-|-?\s*(?:%(?:\(\w*\)?)?|:\w*|{_BOUND}(?:\s*:(?::{_CUT_TYPE})?)?))"
_CUT_ITEM = (
    rf"(?:{_CUT_BOUND}|{_LISTED}"
    rf"|CAST\s*(?:\(\s*(?:{_CUT_BOUND}|{_BOUND}\s+A(?:S(?:\s{_CUT_TYPE})?)?)?)?)"
)
_CUT_ROW = rf"\(\s*(?:{_LISTED}\s*,\s*)*(?:{_CUT_ITEM}|C|CA|CAS)?"
_ROWS = rf"{_LISTED_ROW}(?:\s*,\s*{_LISTED_ROW})*\s*,?"
_IN_CUT = re.compile(
    rf"\bIN\s*\(\s*(?:(?:VALUES\s*)?(?:(?:{_LISTED_ROW}\s*,\s*)*{_CUT_ROW}|{_ROWS})"
    rf"|VALUES|(?:{_LISTED}\s*,\s*)*{_CUT_ITEM}|{_LISTED}(?:\s*,\s*{_LISTED})*\s*,?)"
    r"\s*\*$",
    re.IGNORECASE,
)
# A label written by 1.5.0 or older keeps the minus sign of a negative literal.
_NEGATIVE = re.compile(rf"{MINUS_SIGN}\?", re.IGNORECASE)
# A quoted identifier: "name" (standard) or `name` (MySQL). String literals
# are already "?" in a normalized statement.
_QUOTED = re.compile(r'"((?:[^"]|"")*)"|`((?:[^`]|``)*)`')
_PLAIN = re.compile(r"[A-Za-z_]\w*")
# A dotted name: table.column, schema.table or schema.table.column.
_DOTTED = re.compile(r"(?<![\w.$\"])[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+(?![\w$\"])")
# The words before a table name: the name after them is a table, so the first
# part of a dotted one there is a schema. Not IS DISTINCT FROM.
_TABLE_BEFORE = re.compile(
    r"(?<!DISTINCT )\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+$", re.IGNORECASE
)
_TABLE_NAME = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+([A-Za-z_]\w*)(?![\w.$])", re.IGNORECASE
)
_TABLE_PART = re.compile(r'"(?:[^"]|"")*"|`(?:[^`]|``)*`|[^."`]+')
_ALIAS_NAME = re.compile(r"\bAS\s+([A-Za-z_]\w*)", re.IGNORECASE)
# SQLAlchemy 2.0 labels each ORM column with its table: ``customer.id AS
# customer_id`` (``shop_customer_id`` in a schema, ``_1`` on a clash), and a
# subquery's columns are read by that label (``anon_1.customer_id``); 2.1
# writes ``customer.id`` and ``anon_1.id``.
_COLUMN_ALIAS = re.compile(r"(?<![\w.$])([A-Za-z_]\w*)\.([A-Za-z_]\w*) AS (\w+)")


def _unquote(match: re.Match[str]) -> str:
    """A quoted name without its quotes, when it is a plain name.

    Any other name (with a quote, a dot or a space in it) keeps standard
    double quotes, so that applying ``portable_sql`` again changes nothing.
    """
    double: str | None = match.group(1)
    name: str = (
        double.replace('""', '"')
        if double is not None
        else (match.group(2).replace("``", "`"))
    )
    if _PLAIN.fullmatch(name):
        return name
    return '"' + name.replace('"', '""') + '"'


def _enclosing_select(text: str, at: int) -> bool:
    """Whether the keyword at ``at`` is at the top level or in a subquery.

    False inside a function call, as the FROM of ``EXTRACT(YEAR FROM t.c)``,
    ``TRIM(... FROM t.c)`` or ``SUBSTRING(t.c FROM ?)``, which a column follows.
    """
    depth = 0
    for i in range(at - 1, -1, -1):
        char = text[i]
        if char == ")":
            depth += 1
        elif char == "(":
            if depth == 0:
                return text[i + 1 : i + 8].lstrip().upper().startswith("SELECT")
            depth -= 1
    return True


def _at_table(text: str, start: int) -> bool:
    # the word before a name is near: whitespace is collapsed in a label
    found = _TABLE_BEFORE.search(text, max(0, start - 32), start)
    return found is not None and _enclosing_select(text, found.start())


# What the select lists are found by: quoted text and comments are skipped
# whole, so a "FROM" or a parenthesis in them counts for nothing.
_SELECT_TOKEN = re.compile(
    rf"(?P<skip>{QUOTED})|(?P<word>(?<![.\w$])[A-Za-z_][\w$]*)|(?P<open>\()|(?P<close>\))|;",
    re.VERBOSE | re.DOTALL,
)
# The words that end a select list without a FROM (``SELECT ? UNION ...``).
_LIST_ENDS = frozenset(
    ("UNION", "INTERSECT", "EXCEPT", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT")
    + ("OFFSET", "FETCH", "FOR", "WINDOW", "INTO")
)
_MAIN_VERBS = frozenset(("SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "REPLACE"))


def _collapse_select_lists(text: str) -> str:
    """The statement with the column list of each SELECT as ``...``.

    A migration that adds a column to a table changes the column list of
    every statement the ORM writes for it, and nothing else, so the list is
    left out of the label. Applies to a SELECT statement (also after WITH);
    others are unchanged. Each SELECT whose list names a column of a table
    (``t.name``, outside parentheses) keeps DISTINCT, ALL or DISTINCT ON (...),
    and its list up to the FROM at the same parenthesis depth becomes
    ``...``. That includes the SELECT of a subquery in FROM, JOIN or WHERE,
    while the rest of the subquery stays. A subquery in the list stays too,
    after the ``...`` (``SELECT ..., (SELECT count(*) FROM u WHERE ...) FROM
    t``), so that lists reading other tables keep other labels. A list
    without such a name (``count(*)``, ``1``, ``*``, ``id, name``) does not
    change with the table and is kept, and so is a SELECT without a FROM at
    its own depth.
    """
    tokens = [
        (m.start(), m.end(), m.group().upper(), m.lastgroup)
        for m in _SELECT_TOKEN.finditer(text)
    ]
    words = [t[2] for t in tokens if t[3] == "word"]
    if not words or (
        words[0] != "SELECT"
        and (words[0] != "WITH" or not _main_verb_is_select(tokens))
    ):
        return text
    # (start, end, kept subqueries) of each list that goes
    lists: list[tuple[int, int, list[tuple[int, int]]]] = []
    # depth -> where its open select list starts; the depths only grow along
    # the dict, as a deeper list is removed when its parenthesis closes
    starts: dict[int, int] = {}
    qualified: set[int] = set()  # depths whose open list names a table's column
    distinct_on: set[int] = set()  # depths whose list starts after ON (...)
    opened: dict[int, int] = {}  # depth -> where its parenthesis opened
    subqueries: dict[int, int] = {}  # depth of a subquery -> depth of its list
    kept: dict[int, list[tuple[int, int]]] = {}  # depth -> subqueries in its list
    depth = 0
    previous = ""
    i = 0
    while i < len(tokens):
        start, end, upper, kind = tokens[i]
        i += 1
        if kind == "skip":  # a quoted name may qualify a column: "c d".x
            if depth in starts and upper[:1] in '"`' and text[end : end + 1] == ".":
                qualified.add(depth)
            continue
        if kind == "open":
            depth += 1
            opened[depth] = start
        elif kind == "close":
            starts.pop(depth, None)
            owner = subqueries.pop(depth, None)
            if owner is not None and owner in starts and depth in opened:
                kept[owner].append((opened[depth], end))
            depth -= 1
            if depth in distinct_on:
                distinct_on.discard(depth)
                starts[depth] = end
                qualified.discard(depth)
                kept[depth] = []
        elif kind != "word":  # ;
            starts.pop(depth, None)
        elif previous == "AS":  # an alias, also one named like a keyword
            pass
        elif upper == "FROM" and depth in starts and previous != "DISTINCT":
            begin = starts.pop(depth)
            if depth in qualified:
                lists.append((begin, start, kept[depth]))
        elif upper == "SELECT":
            if previous == "(" and starts:
                subqueries[depth] = next(reversed(starts))
            if i < len(tokens) and tokens[i][2] in ("DISTINCT", "ALL"):
                end = tokens[i][1]
                i += 1
                if (
                    tokens[i - 1][2] == "DISTINCT"
                    and i + 1 < len(tokens)
                    and tokens[i][2] == "ON"
                    and tokens[i + 1][3] == "open"
                ):
                    # the list starts when the parenthesis after ON closes
                    i += 1
                    distinct_on.add(depth)
                    starts.pop(depth, None)
                    previous = "ON"
                    continue
            starts[depth] = end
            qualified.discard(depth)
            kept[depth] = []
        elif upper in _LIST_ENDS:
            starts.pop(depth, None)
        elif depth in starts and text[end : end + 1] == ".":
            qualified.add(depth)
        previous = upper
    edits: list[tuple[int, int, str]] = []
    for begin, finish, spans in lists:
        # the subqueries of the list itself, not those inside one of them
        outer: list[tuple[int, int]] = []
        for span in sorted(spans):
            if not outer or span[0] >= outer[-1][1]:
                outer.append(span)
        if not outer:
            edits.append((begin, finish, " ... "))
            continue
        edits.append((begin, outer[0][0], " ..., "))
        edits.extend(
            (left[1], right[0], ", ") for left, right in itertools.pairwise(outer)
        )
        edits.append((outer[-1][1], finish, " "))
    if not edits:
        return text
    out = []
    at = 0
    for start, end, replacement in sorted(edits):
        if start < at:  # inside a list already left out
            continue
        out.append(text[at:start])
        out.append(replacement)
        at = end
    out.append(text[at:])
    return "".join(out)


def _main_verb_is_select(tokens: list[tuple[int, int, str, str | None]]) -> bool:
    """Whether a WITH statement is a SELECT: its first verb outside parentheses."""
    depth = 0
    for _start, _end, upper, kind in tokens:
        if kind == "open":
            depth += 1
        elif kind == "close":
            depth -= 1
        elif depth == 0 and kind == "word" and upper in _MAIN_VERBS:
            return upper == "SELECT"
    return False


def _drop_column_alias(match: re.Match[str], renamed: dict[str, str]) -> str:
    table, column, alias = match.groups()
    label = f"{table}_{column}"
    if re.fullmatch(rf"(?:\w+_)?{re.escape(label)}(?:_\d+)?", alias):
        renamed[alias] = column
        return f"{table}.{column}"
    return match.group()  # an alias the code wrote, or a CAST(t.c AS type)


@functools.lru_cache(maxsize=512)
def current_label(label: str) -> str:
    """A label, or a pattern for one, as this version writes it.

    1.5.0 and older kept the minus sign of a negative number and spelled out a
    list of tuples; an ignore copied from their report must still match.
    """
    text = _IN_LISTED.sub("IN (...)", _NEGATIVE.sub("?", label))
    return _IN_CUT.sub("IN (...)*", text)


@functools.lru_cache(maxsize=2048)
def portable_sql(sql: str) -> str:
    """A normalized statement as a label that depends on no database or column.

    The schema of a table, identifier quotes, the driver's placeholder style
    (with a PostgreSQL cast on a parameter) and SQLAlchemy 2.0's column
    labels are left out, and so is the column list of a SELECT (see
    ``_collapse_select_lists``). Applying it again changes nothing. Pure, and
    the same labels come back for every test, so the last 2048 are remembered.
    """
    return _collapse_select_lists(_portable_names(sql))


def _portable_names(sql: str) -> str:
    """The statement without schemas, quotes, placeholder style and 2.0 labels."""
    text = _NEGATIVE.sub("?", _PARAMETER.sub("?", sql))
    text = _IN_LISTED.sub("IN (...)", text)
    text = _QUOTED.sub(_unquote, text)
    chains = list(_DOTTED.finditer(text))
    schemas: set[str] = set()
    # names that are tables or aliases in this statement: a dotted name that
    # starts with one is a column, not schema.table
    names = {m.group(1) for m in _TABLE_NAME.finditer(text)}
    names.update(m.group(1) for m in _ALIAS_NAME.finditer(text))
    at_table = [_at_table(text, m.start()) for m in chains]
    for match, table in zip(chains, at_table, strict=True):
        parts = match.group().split(".")
        if table:
            schemas.update(parts[:-1])
            names.add(parts[-1])
        else:
            schemas.update(parts[:-2])
    out = []
    end = 0
    for match, table in zip(chains, at_table, strict=True):
        parts = match.group().split(".")
        if table:
            parts = parts[-1:]
        elif len(parts) > 2:
            parts = parts[-2:]
        elif parts[0] in schemas and parts[0] not in names:
            parts = parts[1:]
        out.append(text[end : match.start()])
        out.append(".".join(parts))
        end = match.end()
    out.append(text[end:])
    renamed: dict[str, str] = {}
    text = _COLUMN_ALIAS.sub(lambda m: _drop_column_alias(m, renamed), "".join(out))
    if renamed:
        text = re.sub(
            r"\b(anon_\d+)\.(" + "|".join(map(re.escape, renamed)) + r")\b",
            lambda m: f"{m.group(1)}.{renamed[m.group(2)]}",
            text,
        )
    return text


def portable_table(label: str) -> str:
    """A table label (``"scheduler"."job"``, ``scheduler.job``) without its schema."""
    parts: list[str] = _TABLE_PART.findall(label)
    if not parts:
        return label
    last = parts[-1]
    if len(last) >= 2 and last[0] == last[-1] and last[0] in '"`':
        quote = last[0]
        return last[1:-1].replace(quote * 2, quote)
    return last


def portable(identity: Identity) -> Identity:
    """The identity as the baseline keeps and compares it (see the module doc)."""
    kind, label, file, function = identity
    if kind in (KIND_REPEAT, KIND_WRITE_LOOP):
        label = portable_sql(label)
    elif kind == KIND_MISSING_INDEX:
        label = portable_table(label)
    return (kind, label, file, function)


def key(finding: Finding) -> Identity:
    """The identity of a finding as a baseline entry."""
    return portable(finding.identity)


class BaselineError(ValueError):
    """The baseline file cannot be used; the message says why."""


def _sort_key(identity: Identity) -> tuple[str, str, str, str, int, int]:
    kind, label, file, function = identity
    # None sorts before any string, and the order never depends on the run
    return (kind, label, file or "", function or "", file is None, function is None)


def sorted_identities(identities: Iterable[Identity]) -> list[Identity]:
    return sorted(set(identities), key=_sort_key)


def dumps(identities: Iterable[Identity]) -> str:
    """The file text for these identities: sorted, indented, ends with a newline.

    Labels are written in their portable form.
    """
    entries = [
        {"kind": kind, "label": label, "file": file, "function": function}
        for kind, label, file, function in sorted_identities(
            portable(identity) for identity in identities
        )
    ]
    document = {"version": SCHEMA_VERSION, "findings": entries}
    text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        pass
    else:
        return text
    # A path that is not valid UTF-8 reaches an identity as a lone surrogate
    # (surrogateescape), which UTF-8 cannot encode. \udcXX escapes are plain
    # ASCII and read back as the same string.
    return json.dumps(document, indent=2, ensure_ascii=True) + "\n"


def write(path: Path, identities: Iterable[Identity]) -> None:
    """Write the baseline atomically, with ``\\n`` line ends on every platform."""
    atomic_write_text(path, dumps(identities))


_ENTRY_KEYS = ("kind", "label", "file", "function")


def _check_misspelled_keys(entry: dict[Any, Any], where: str) -> None:
    """Reject an unknown key that looks like a missing identity key.

    Other unknown keys are ignored: a later release may add keys to an entry
    without a new version (docs/stability.md), and this one must still read
    the file. A misspelled ``file`` or ``function`` would otherwise be read as
    null, and the entry would quietly match nothing.
    """
    missing = [key for key in _ENTRY_KEYS if key not in entry]
    for key in sorted(str(k) for k in entry if k not in _ENTRY_KEYS):
        close = difflib.get_close_matches(key.lower(), missing, n=1, cutoff=0.75)
        if close:
            raise BaselineError(
                f"{where} has an unknown key {key!r}; did you mean {close[0]!r}?"
            )


def _entry_identity(entry: Any, index: int, path: Path) -> Identity:
    where = f"{path}: findings[{index}]"
    if not isinstance(entry, dict):
        raise BaselineError(f"{where} must be an object, got {entry!r}")
    _check_misspelled_keys(entry, where)
    for key in ("kind", "label"):
        if not isinstance(entry.get(key), str) or not entry[key]:
            raise BaselineError(f"{where}: {key!r} must be a non-empty string")
    for key in ("file", "function"):
        value = entry.get(key)
        if value is not None and not isinstance(value, str):
            raise BaselineError(f"{where}: {key!r} must be a string or null")
    return portable(
        (entry["kind"], entry["label"], entry.get("file"), entry.get("function"))
    )


# A baseline is four levels deep; the limit only has to stay far from the
# interpreter's own recursion limit, which differs per Python version and platform.
_MAX_NESTING = 100
_NESTING_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[\[{]|[\]}]', re.DOTALL)


def _too_deep(text: str) -> bool:
    """Whether arrays or objects nest past the limit, found without recursion."""
    depth = 0
    for match in _NESTING_TOKEN.finditer(text):
        token = match.group()
        if token in "[{":
            depth += 1
            if depth > _MAX_NESTING:
                return True
        elif token in "]}":
            depth -= 1
    return False


def parse(text: str, path: Path) -> frozenset[Identity]:
    """The identities in the file text; raise BaselineError when it is invalid."""
    if _too_deep(text):
        # checked first: json would recurse, and the RecursionError it ends in can
        # surface again later (as an unraisable exception) on some interpreters
        raise BaselineError(f"{path} is not a queryguard baseline (nested too deep)")
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise BaselineError(f"{path} is not valid JSON: {exc}") from None
    except RecursionError:
        # json raises it, not ValueError, for arrays or objects nested too deep
        raise BaselineError(
            f"{path} is not a queryguard baseline (nested too deep)"
        ) from None
    if not isinstance(document, dict) or "version" not in document:
        raise BaselineError(
            f"{path} is not a queryguard baseline (no 'version' field); "
            "regenerate it with --queryguard-update-baseline"
        )
    version = document["version"]
    if version != SCHEMA_VERSION or isinstance(version, bool):
        raise BaselineError(
            f"{path} has version {version!r}, but this pytest-queryguard reads "
            f"version {SCHEMA_VERSION}; upgrade the plugin or regenerate the file "
            "with --queryguard-update-baseline"
        )
    entries = document.get("findings")
    if not isinstance(entries, list):
        raise BaselineError(f"{path}: 'findings' must be a list")
    return frozenset(_entry_identity(entry, i, path) for i, entry in enumerate(entries))


def load(path: Path) -> frozenset[Identity]:
    """Read the baseline file; raise BaselineError when it is missing or invalid."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise BaselineError(
            f"baseline file {path} does not exist; create it with "
            "--queryguard-update-baseline"
        ) from None
    except (OSError, UnicodeDecodeError) as exc:
        raise BaselineError(f"cannot read baseline file {path}: {exc}") from None
    return parse(text, path)


# (file, function) of a test that ran, as an entry names its call site
TestKey = tuple[str | None, str]


def updated(
    before: frozenset[Identity],
    seen: Iterable[Identity],
    executed: Iterable[TestKey],
    narrowed: bool,
) -> tuple[frozenset[Identity], frozenset[Identity]]:
    """(the entries an update writes, those of them kept from ``before``).

    A full run writes what it saw. After a run that did not aim at the whole
    suite, only tests that ran may replace their entries: an entry whose
    (file, function) is no test that ran stays, whether its test was left
    out or deleted (a full run prunes it).
    """
    after = frozenset(seen)
    if not narrowed:
        return after, frozenset()
    ran = frozenset(executed)
    kept = frozenset(
        entry for entry in before - after if (entry[2], entry[3]) not in ran
    )
    return after | kept, kept


def pruned(
    before: frozenset[Identity],
    seen: Iterable[Identity],
    executed: Iterable[TestKey],
    narrowed: bool,
) -> tuple[frozenset[Identity], frozenset[Identity]]:
    """``updated`` that only removes: an entry no finding matched goes, a
    finding without an entry is not added."""
    return updated(before, before & frozenset(seen), executed, narrowed)


def stale(
    baseline: frozenset[Identity],
    seen: Iterable[Identity],
    executed: Iterable[TestKey],
    partial: bool,
) -> list[Identity]:
    """The entries no finding matched, sorted.

    After a partial run, only an entry of a test that ran can be told stale,
    as in a partial update (an entry outside the tests is never).
    """
    unmatched = baseline - frozenset(seen)
    if partial:
        ran = frozenset(executed)
        unmatched = frozenset(
            entry for entry in unmatched if (entry[2], entry[3]) in ran
        )
    return sorted_identities(unmatched)


def split(
    findings: Iterable[Finding], baseline: frozenset[Identity]
) -> tuple[list[Finding], list[Finding]]:
    """(findings not in the baseline, findings in it)."""
    new: list[Finding] = []
    known: list[Finding] = []
    for finding in findings:
        (known if key(finding) in baseline else new).append(finding)
    return new, known
