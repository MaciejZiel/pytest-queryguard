"""A SELECT that reads no table and takes no value is not counted by the
repeat rules: a connection check or a clock read repeated in a loop."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from pytest_queryguard import QueryBudgetExceeded, max_queries, record_queries
from pytest_queryguard.collector import QueryCollector
from pytest_queryguard.detectors import RepeatFinding, detect
from pytest_queryguard.events import CallSite, StatementEvent

# The tests run the repeats they describe; the outer plugin must not fail them.
pytestmark = pytest.mark.allow_nplusone

SITE = CallSite(filename="app.py", lineno=10, function="wait_ready")


def _detect(sql: str, n: int, params: object = (), small: int | None = None) -> list:
    c = QueryCollector()
    c.statements.extend(
        StatementEvent(sql, SITE, None, parameters=params) for _ in range(n)
    )
    return list(
        detect(
            c,
            relationship_threshold=2,
            repeat_threshold=5,
            small_repeat_threshold=small,
        )
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "select 1",
        "(SELECT 1)",
        "/* ping */ SELECT 1",
        "SELECT CURRENT_TIMESTAMP",
        "SELECT now()",
        "SELECT version()",
        "SELECT 1 FROM DUAL",
        "SELECT 1 AS ok, CURRENT_DATE",
    ],
)
def test_a_repeated_probe_is_not_a_finding(sql: str) -> None:
    assert _detect(sql, 12) == []
    assert _detect(sql, 3, small=2) == []


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT nextval('order_seq')",  # one number per row
        "SELECT order_seq.NEXTVAL FROM DUAL",
        "SELECT NEXT VALUE FOR order_seq",
        "SELECT LAST_INSERT_ID()",
        "SELECT lastval()",
        "SELECT SCOPE_IDENTITY()",
        "SELECT @@IDENTITY",
        "SELECT gen_random_uuid()",
        "SELECT o.id FROM DUAL, orders o",
        "SELECT 1 WHERE 1 = 1",
        "SELECT pg_sleep(1)",
        "SELECT 1 WHERE EXISTS (SELECT 1 FROM orders WHERE id = 7)",
        "SELECT (SELECT count(*) FROM orders)",
        "SELECT 1 FROM dual_table",
        "SELECT id FROM orders",
        "WITH x AS (SELECT 1) SELECT * FROM x",
    ],
)
def test_a_statement_that_reads_something_is_still_reported(sql: str) -> None:
    (finding,) = _detect(sql, 6)
    assert isinstance(finding, RepeatFinding)


def test_a_probe_with_bound_parameters_is_still_reported() -> None:
    (finding,) = _detect("SELECT ? AS anon_1", 6, params=(1,))
    assert isinstance(finding, RepeatFinding)


class _AmbiguousParameters:
    """Like a numpy array: truth testing raises."""

    def __len__(self) -> int:
        raise ValueError("ambiguous")

    def __bool__(self) -> bool:
        raise ValueError("ambiguous")


def test_parameters_that_cannot_be_measured_keep_the_statement_counted() -> None:
    (finding,) = _detect("SELECT ?, ?", 6, params=_AmbiguousParameters())
    assert isinstance(finding, RepeatFinding)


def test_a_probe_loop_on_a_real_connection_is_not_n_plus_one() -> None:
    engine = create_engine("sqlite://")
    with record_queries() as log, engine.connect() as conn:
        for _ in range(8):
            conn.execute(text("SELECT 1"))
            conn.execute(text("SELECT CURRENT_TIMESTAMP"))
    assert log.count == 16
    log.assert_no_nplusone()


def test_budgets_still_count_probes() -> None:
    engine = create_engine("sqlite://")
    with pytest.raises(QueryBudgetExceeded), max_queries(3), engine.connect() as conn:
        for _ in range(4):
            conn.execute(text("SELECT 1"))
