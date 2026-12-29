"""Whether a table holds several rows for one value of a column, for the fix hint.

Read from the models when a message is written, never while the tests run.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from typing import Any

# the table of FROM app.orders AS orders_1 (AS is left out on Oracle)
_ALIASED = r'\b(?:FROM|JOIN) (?:"?\w+"?\.)?"?(\w+)"? (?:AS )?"?{}"?(?!\w)'
_ONE_TABLE = re.compile(r'\bFROM "?(\w+)"?(?: AS \w+)? WHERE\b', re.IGNORECASE)


def repeats(sql: str, column: str, django: bool) -> bool:
    """Whether the filter column of ``sql`` is known not to be unique.

    ``column`` as the statement names it, without quotes: ``orders.user_id``, or
    ``user_id`` when the statement reads one table. False when no model has the
    column, or it has a key of its own in one of them.
    """
    table, _, name = column.rpartition(".")
    if not table:
        match = _ONE_TABLE.search(sql)
        if match is None:
            return False
        table = match.group(1)
    elif match := re.search(_ALIASED.format(re.escape(table)), sql, re.IGNORECASE):
        table = match.group(1)
    found = list((_django if django else _sqlalchemy)(table, name))
    return bool(found) and all(found)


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
