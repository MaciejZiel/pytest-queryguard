"""The baseline file: findings a project knows about and accepts for now.

A baseline lists the identities (``Finding.identity``: kind, label, file and
function) of findings that existed when it was written. A finding on the list
does not fail or warn; anything else is reported as usual. The file holds no
line numbers and no counts, so editing code above a finding or loading a few
more rows does not invalidate an entry.

Labels that carry SQL or a table name are kept and compared in a portable form
(``portable``): without schema qualifiers, identifier quotes, the placeholder
style of the driver and SQLAlchemy 2.0's column aliases, so one file matches
on SQLite and PostgreSQL, and on SQLAlchemy 2.0 and 2.1. A file written before
that, with the label as the finding has it, reads into the same form.
"""

from __future__ import annotations

import difflib
import functools
import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .fileio import atomic_write_text
from .findings import KIND_MISSING_INDEX, KIND_REPEAT, KIND_WRITE_LOOP, Finding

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


def _drop_column_alias(match: re.Match[str], renamed: dict[str, str]) -> str:
    table, column, alias = match.groups()
    label = f"{table}_{column}"
    if re.fullmatch(rf"(?:\w+_)?{re.escape(label)}(?:_\d+)?", alias):
        renamed[alias] = column
        return f"{table}.{column}"
    return match.group()  # an alias the code wrote, or a CAST(t.c AS type)


@functools.lru_cache(maxsize=2048)
def portable_sql(sql: str) -> str:
    """A normalized statement as a label that does not depend on the database.

    The schema of a table, identifier quotes, the driver's placeholder style
    (with a PostgreSQL cast on a parameter) and SQLAlchemy 2.0's column
    labels are left out. Applying it again changes nothing. Pure, and the
    same labels come back for every test, so the last 2048 are remembered.
    """
    text = _PARAMETER.sub("?", sql)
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
