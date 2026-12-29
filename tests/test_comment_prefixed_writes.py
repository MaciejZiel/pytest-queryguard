from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from pytest_queryguard import listeners, record_queries, sqltext

# pytester-free, but the outer plugin watches these queries too.
pytestmark = pytest.mark.allow_nplusone

PREFIXES = ["", "/* traceparent=00-abc-def-01 */ ", "-- tag\n", "  /* a */ -- b\n"]


def _run(prefix: str, **kwargs: int) -> list[str]:
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE t (a INTEGER)"))
        with record_queries() as log:
            for i in range(6):
                conn.execute(text(f"{prefix}INSERT INTO t (a) VALUES (:a)"), {"a": i})
    try:
        log.assert_no_nplusone(**kwargs)
    except AssertionError as exc:
        return [str(exc)]
    return []


@pytest.mark.parametrize("prefix", PREFIXES)
def test_an_insert_loop_is_not_a_repeated_statement(prefix: str) -> None:
    assert _run(prefix, repeat_threshold=5) == []


@pytest.mark.parametrize("prefix", PREFIXES)
def test_an_insert_loop_is_a_write_loop(prefix: str) -> None:
    (message,) = _run(prefix, write_loop_threshold=5)
    assert "the same INSERT ran 6 times" in message
    assert "WHERE id IN" not in message


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("verb", ["INSERT", "update", "Delete"])
def test_is_write_skips_leading_comments(prefix: str, verb: str) -> None:
    assert sqltext.is_write(f"{prefix}{verb} x")
    assert listeners._is_write(f"{prefix}{verb} x")


@pytest.mark.parametrize(
    "sql", ["", "SELECT 1", "/* INSERT */ SELECT 1", "-- INSERT\nSELECT 1", "/* open"]
)
def test_is_write_rejects_other_statements(sql: str) -> None:
    assert not sqltext.is_write(sql)


@pytest.mark.parametrize(
    ("sql", "verb"),
    [
        ("update t set a = 1", "UPDATE"),
        ("/* tag */ DELETE FROM t", "DELETE"),
        ("REPLACE INTO t VALUES (1)", "REPLACE"),
        ("MERGE INTO t USING u ON t.a = u.a", "MERGE"),
        ("WITH c AS (SELECT 1) INSERT INTO t SELECT * FROM c", "INSERT"),
        ("WITH c AS (SELECT 1) REPLACE INTO t SELECT * FROM c", "REPLACE"),
        ("WITH c AS (SELECT 1), d AS (SELECT 2) UPDATE t SET a = 1", "UPDATE"),
        (
            "WITH c AS NOT MATERIALIZED (DELETE FROM t RETURNING a) SELECT * FROM c",
            "DELETE",
        ),
        ("(WITH c AS (DELETE FROM t RETURNING a) SELECT * FROM c)", "DELETE"),
        ("WITH c AS (SELECT 1), /* , */ d AS (SELECT 2) DELETE FROM t", "DELETE"),
        ('WITH c AS (SELECT 1), "d" AS (SELECT 2) MERGE INTO t USING d', "MERGE"),
        ("WITH merge AS (SELECT 1), c AS (DELETE FROM t) SELECT 1", "DELETE"),
        (
            (
                "WITH c AS (WITH d AS (SELECT 1) INSERT INTO t SELECT 1 RETURNING a) "
                "SELECT * FROM c"
            ),
            "INSERT",
        ),
        (
            (
                "WITH RECURSIVE c(a) AS (SELECT 1) SEARCH DEPTH FIRST BY a SET o "
                "UPDATE t SET a = 1"
            ),
            "UPDATE",
        ),
        (
            (
                'WITH RECURSIVE c(a) AS (SELECT 1) SEARCH DEPTH FIRST BY a SET "o" '
                "UPDATE t SET a = 1"
            ),
            "UPDATE",
        ),
        # reads, some with a write verb somewhere
        ("WITH a AS (SELECT 1), merge AS (SELECT ? AS x) SELECT * FROM merge", None),
        ("WITH a AS (SELECT 1), delete AS (SELECT 2) SELECT * FROM delete", None),
        ("WITH a AS (SELECT 1), `replace` AS (SELECT 2) SELECT 1", None),
        ("WITH a AS (SELECT 1), [merge] AS (SELECT 2) SELECT 1", None),
        ("WITH /* c */ update AS (SELECT 1) SELECT * FROM update", None),
        ("WITH a AS (SELECT 1), replace(x) AS (SELECT 2) SELECT 1", None),
        ("WITH RECURSIVE merge AS (SELECT 1) SELECT * FROM merge", None),
        ("WITH c(replace, x) AS (SELECT 1, 2) SELECT * FROM c", None),
        ("WITH c(x, merge) AS (SELECT 1, 2) SELECT * FROM c", None),
        ("WITH c AS (SELECT (delete) FROM t) SELECT * FROM c", None),
        ("WITH c AS (SELECT max(a) merge FROM t) SELECT (a) merge FROM c", None),
        (
            "WITH c AS (WITH d AS (SELECT 1), merge AS (SELECT 2) SELECT 1) SELECT 1",
            None,
        ),
        (
            (
                "WITH RECURSIVE c(merge) AS (SELECT 1) SEARCH DEPTH FIRST BY merge "
                "SET replace SELECT * FROM c"
            ),
            None,
        ),
        ("SELECT 1", None),
        ("WITH c AS (SELECT 1) SELECT * FROM c FOR UPDATE", None),
        ("WITH c AS (SELECT * FROM t FOR UPDATE) SELECT * FROM c", None),
        ("WITH c AS (SELECT replace(a, 'x', 'y') FROM t) SELECT * FROM c", None),
        ("WITH c AS (SELECT 'a) DELETE FROM t') SELECT * FROM c", None),
        ('WITH "delete" AS (SELECT 1) SELECT * FROM "delete"', None),
        ("WITH merge AS (SELECT 1) SELECT * FROM merge", None),
        ("WITH c AS (SELECT 1 /* ( */) SELECT id FROM c", None),
        ("/* open", None),
        ("", None),
    ],
)
def test_write_verb(sql: str, verb: str | None) -> None:
    assert sqltext.write_verb(sql) == verb
