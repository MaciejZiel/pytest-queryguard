"""What the models say about the columns of a statement, for the fix hint.

Read from the models when a message is written, never while the tests run.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from typing import Any

# the table of FROM app.orders AS orders_1 (AS is left out on Oracle), also after
# a comma: FROM users u, orders o
_ALIASED = r'(?:\b(?:FROM|JOIN) |, ?)(?:"?\w+"?\.)?"?(\w+)"? (?:AS )?"?{}"?(?!\w)'
_ONE_TABLE = re.compile(r'\bFROM "?(\w+)"?(?: AS \w+)? WHERE\b', re.IGNORECASE)

_COLUMNS = re.compile(
    r'SELECT (?P<columns>[\w.", ]+?)\s+FROM (?:"?\w+"?\.)?"?(?P<table>\w+)"?\s+WHERE\b'
)


def repeats(sql: str, column: str, django: bool) -> bool | None:
    """Whether several rows can have one value of the filter column of ``sql``.

    ``column`` as the statement names it, without quotes: ``orders.user_id``, or
    ``user_id`` when the statement reads one table. False when the column has a
    key of its own, None when no model has it or two of them differ.
    """
    table, _, name = column.rpartition(".")
    if not table:
        match = _ONE_TABLE.search(sql)
        if match is None:
            return None
        table = match.group(1)
    elif tables := set(
        # the names before FROM are columns with a label
        re.findall(
            _ALIASED.format(re.escape(table)),
            sql[sql.upper().find("FROM ") :],
            re.IGNORECASE,
        )
    ):
        if len(tables) > 1:  # a subquery uses the name for another table
            return None
        table = tables.pop()
    found = set((_django if django else _sqlalchemy)(table, name))
    return found.pop() if len(found) == 1 else None


def set_by_update(sql: str | None) -> list[str]:
    """The columns ``SELECT t.a, t.b FROM t WHERE ...`` reads, when the models
    show that the database sets each of them in an UPDATE
    (``onupdate=func.now()``, ``server_onupdate``); [] otherwise."""
    from ._compat import mapped_tables

    match = _COLUMNS.match((sql or "").replace("`", '"'))  # MySQL's quotes
    if match is None:
        return []
    table = match["table"]
    names = re.findall(rf'(?<!\w)"?{table}"?\."?(\w+)"?', match["columns"])
    for name in names:
        columns = [t.columns[name] for t in mapped_tables(table) if name in t.columns]
        if not columns or not all(_by_database(column) for column in columns):
            return []
    return names


def base_class(name: str) -> str | None:
    """The class at the top of the mapped hierarchy of ``name``: SQLAlchemy reads
    ``eager_defaults`` only there. None when classes of that name have others."""
    from ._compat import mapped

    bases = {mapper.base_mapper.class_.__name__ for mapper in mapped(name)}
    return next(iter(bases), name) if len(bases) < 2 else None


def _by_database(column: Any) -> bool:
    onupdate = column.onupdate
    return column.server_onupdate is not None or bool(
        onupdate is not None and getattr(onupdate, "is_clause_element", False)
    )


def _alone(key: Sequence[Any], column: str) -> bool:
    """Whether a unique key is the column alone, or an expression of it (DESC)."""
    return len(key) == 1 and bool(re.search(rf"\b{re.escape(column)}\b", str(key[0])))


def _sqlalchemy(name: str, column: str) -> Iterator[bool]:
    from sqlalchemy import PrimaryKeyConstraint, UniqueConstraint

    from ._compat import mapped_tables

    for table in mapped_tables(name):
        found = next((c for c in table.columns if c.name == column), None)
        if found is None:
            continue  # a table of another database
        keys = [
            *(
                list(constraint.columns)
                for constraint in table.constraints
                if isinstance(constraint, (PrimaryKeyConstraint, UniqueConstraint))
            ),
            *(list(index.expressions) for index in table.indexes if index.unique),
        ]
        yield not found.unique and not any(_alone(key, column) for key in keys)


def _django(name: str, column: str) -> Iterator[bool]:
    from django.apps import apps
    from django.db.models import UniqueConstraint

    for model in apps.get_models(include_auto_created=True):
        options: Any = model._meta
        if options.db_table != name or options.proxy:
            continue
        field = next((f for f in options.local_fields if f.column == column), None)
        if field is None:
            continue
        keys = [
            *options.unique_together,
            *(
                (*constraint.fields, *constraint.expressions)
                for constraint in options.constraints
                if isinstance(constraint, UniqueConstraint)
            ),
        ]
        yield not field.unique and not any(_alone(key, field.name) for key in keys)
