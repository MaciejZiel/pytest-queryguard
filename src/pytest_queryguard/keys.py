"""Whether a table holds several rows for one value of a column, for the fix hint.

Read from the models when a message is written, never while the tests run.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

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
    found = list((_django if django else _sqlalchemy)(table, name))
    return bool(found) and all(found)


def _sqlalchemy(name: str, column: str) -> Iterator[bool]:
    from sqlalchemy import PrimaryKeyConstraint, UniqueConstraint

    from ._compat import mapped_tables

    for table in mapped_tables(name):
        found = next((c for c in table.columns if c.name == column), None)
        if found is None:
            continue  # a table of another database
        keys = [
            *(
                constraint.columns
                for constraint in table.constraints
                if isinstance(constraint, (PrimaryKeyConstraint, UniqueConstraint))
            ),
            *(index.columns for index in table.indexes if index.unique),
        ]
        # no columns: a key of expressions, which may be this column's
        yield not (
            found.unique or any([c.name for c in key] in ([column], []) for key in keys)
        )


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
            *(c.fields for c in options.constraints if isinstance(c, UniqueConstraint)),
        ]
        # no fields: a key of expressions, as above
        yield not (
            field.unique or any(tuple(key) in ((field.name,), ()) for key in keys)
        )
