"""assert_queries_do_not_grow(): the statement count must not grow with the size."""

from __future__ import annotations

import asyncio
import re
import threading
import warnings
from collections.abc import Callable, Iterator

import pytest
from sqlalchemy import Engine, create_engine, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, joinedload, selectinload, sessionmaker
from sqlalchemy.pool import StaticPool

from pytest_queryguard import (
    QueryBudgetExceeded,
    QueryGuardWarning,
    QueryLog,
    assert_queries_do_not_grow,
    assert_queries_do_not_grow_async,
)
from tests.models import Base, Customer, Order

# The outer plugin measures these tests too; some cause N+1 on purpose.
pytestmark = pytest.mark.allow_nplusone


_ENGINES: list[Engine] = []


@pytest.fixture(autouse=True)
def _dispose_engines() -> Iterator[None]:
    yield
    while _ENGINES:
        _ENGINES.pop().dispose()


def _engine() -> Engine:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    _ENGINES.append(engine)
    return engine


def _seed(session: Session, rows: int) -> None:
    ids = range(1, rows + 1)
    session.add_all(Customer(id=i, name=f"customer {i}") for i in ids)
    session.add_all(Order(id=i, customer_id=i) for i in ids)
    session.commit()
    session.expunge_all()


@pytest.fixture
def make_session() -> Iterator[Callable[[int], Session]]:
    sessions: list[Session] = []

    def make(rows: int) -> Session:
        session = sessionmaker(_engine())()
        _seed(session, rows)
        sessions.append(session)
        return session

    yield make
    for session in sessions:
        session.close()


def list_orders(session: Session) -> list[str]:
    query = select(Order).options(joinedload(Order.customer))
    return [order.customer.name for order in session.scalars(query)]


def list_orders_lazy(session: Session) -> list[str]:
    return [order.customer.name for order in session.scalars(select(Order))]


def _ours(record: pytest.WarningsRecorder) -> warnings.WarningMessage:
    """The plugin's warning: a ResourceWarning of a connection that another
    test left to the garbage collector can be recorded before it."""
    return next(w for w in record if issubclass(w.category, QueryGuardWarning))


def test_a_constant_count_passes_and_returns_the_log_of_each_size(
    make_session: Callable[[int], Session],
) -> None:
    logs = assert_queries_do_not_grow(
        list_orders, sizes=(10, 1, 50), setup=make_session
    )
    assert list(logs) == [1, 10, 50]
    assert all(isinstance(log, QueryLog) for log in logs.values())
    assert [log.count for log in logs.values()] == [1, 1, 1]


def test_setup_is_not_recorded(make_session: Callable[[int], Session]) -> None:
    # the seeding sends one INSERT per row: counted, it would grow
    logs = assert_queries_do_not_grow(list_orders, setup=make_session)
    assert all("INSERT" not in query.sql for log in logs.values() for query in log)


def test_a_lazy_load_per_row_fails_with_the_counts_and_the_fix(
    make_session: Callable[[int], Session],
) -> None:
    with pytest.raises(QueryBudgetExceeded) as info:
        assert_queries_do_not_grow(
            list_orders_lazy, sizes=(1, 10, 50), setup=make_session
        )
    message = str(info.value)
    lines = message.splitlines()
    assert lines[0] == (
        "queryguard: the number of statements grows with the size: "
        "2 at size 1, 11 at size 10, 51 at size 50"
    )
    # SQLAlchemy 2.0 adds column labels (customers.id AS customers_id), and
    # the MySQL job's driver writes %(pk_1)s
    shown = [
        re.sub(r"%\(\w+\)s|%s", "?", re.sub(r" AS \w+", "", line)) for line in lines
    ]
    assert (
        "  SELECT customers.id, customers.name FROM customers "
        "WHERE customers.id = ?" in shown
    )
    assert (
        "  ran 1 time at size 1, 10 times at size 10, 50 times at size 50 "
        "(loads Order.customer)" in lines
    )
    first = next(line for line in lines if line.startswith("  first at "))
    assert first.endswith(" in list_orders_lazy")
    assert "test_queries_do_not_grow.py:" in first
    assert (
        "  fix: load Order.customer with the query that loads the Order rows:" in lines
    )
    assert "       .options(joinedload(Order.customer)) for a many-to-one," in lines
    # the order query does not grow, so it is not listed
    assert "FROM orders" not in message
    assert lines[-1].endswith("/recipes-query-count-scaling.html")


def test_without_setup_fn_gets_the_size() -> None:
    engine = _engine()
    seen = []

    def lookups(size: int) -> None:
        seen.append(size)
        with engine.connect() as conn:
            for i in range(size):
                conn.execute(select(Customer).where(Customer.id == i))

    with pytest.raises(QueryBudgetExceeded) as info:
        assert_queries_do_not_grow(lookups, sizes=[2, 5])
    assert seen == [2, 5]
    message = str(info.value)
    assert "2 at size 2, 5 at size 5" in message
    assert "ran 2 times at size 2, 5 times at size 5" in message
    assert "fix: fetch all rows in one query (WHERE id IN (...))" in message


def test_a_write_per_row_gets_the_write_fix() -> None:
    engine = _engine()

    def add(size: int) -> None:
        with engine.begin() as conn:
            for i in range(size):
                conn.execute(insert(Customer).values(id=1000 * size + i, name="x"))

    with pytest.raises(QueryBudgetExceeded, match="write the rows together"):
        assert_queries_do_not_grow(add, sizes=(1, 3))


def test_an_update_per_row_gets_the_update_fix() -> None:
    engine = _engine()
    with engine.begin() as conn:
        conn.execute(insert(Customer), [{"id": i, "name": "x"} for i in range(1, 6)])

    def rename(size: int) -> None:
        with engine.begin() as conn:
            for i in range(1, size + 1):
                conn.execute(
                    update(Customer).where(Customer.id == i).values(name=f"n{size}")
                )

    with pytest.raises(QueryBudgetExceeded, match="bulk UPDATE by primary key"):
        assert_queries_do_not_grow(rename, sizes=(1, 3))


def test_a_growing_eager_load_gets_the_batched_fix_not_the_loader_fix(
    make_session: Callable[[int], Session],
) -> None:
    def per_order(session: Session) -> None:
        # selectinload already, but the query runs once per row
        for order_id in session.scalars(select(Order.id)).all():
            query = (
                select(Customer)
                .where(Customer.id == order_id)
                .options(selectinload(Customer.orders))
            )
            session.scalars(query).all()

    with pytest.raises(QueryBudgetExceeded) as info:
        assert_queries_do_not_grow(per_order, sizes=(1, 4), setup=make_session)
    message = str(info.value)
    assert "(loads Customer.orders)" in message
    assert "selectinload(Customer.orders)) for a collection" not in message
    assert "already fetches several rows with IN (...)" in message


def test_a_statement_that_grows_fails_even_when_the_total_does_not() -> None:
    engine = _engine()
    warm: list[int] = []

    def cached_then_per_row(size: int) -> None:
        with engine.connect() as conn:
            if not warm:  # the first run fills a cache with two queries
                conn.execute(text("select 'config'"))
                conn.execute(text("select 'config'"))
                warm.append(1)
            for i in range(size):
                conn.execute(select(Customer).where(Customer.id == i))

    with pytest.raises(QueryBudgetExceeded) as info:
        assert_queries_do_not_grow(cached_then_per_row, sizes=(1, 3))
    message = str(info.value)
    assert message.splitlines()[0] == (
        "queryguard: a statement runs more often at a larger size "
        "(statements in total: 3 at size 1, 3 at size 3)"
    )
    assert "ran 1 time at size 1, 3 times at size 3" in message
    assert "config" not in message


def test_a_lazy_result_is_consumed_inside_the_recording(
    make_session: Callable[[int], Session],
) -> None:
    def lazy(session: Session) -> Iterator[str]:
        return (order.customer.name for order in session.scalars(select(Order)))

    with pytest.raises(QueryBudgetExceeded, match="2 at size 1, 10 at size 9"):
        assert_queries_do_not_grow(lazy, sizes=(1, 9), setup=make_session)


def test_fewer_statements_at_a_larger_size_pass() -> None:
    engine = _engine()

    def shrinking(size: int) -> None:
        with engine.connect() as conn:
            for _ in range(10 - size):
                conn.execute(text("select 1"))

    logs = assert_queries_do_not_grow(shrinking, sizes=(1, 5))
    assert [log.count for log in logs.values()] == [9, 5]


def test_statements_from_other_threads_count() -> None:
    engine = _engine()

    def threaded(size: int) -> None:
        def work() -> None:
            with engine.connect() as conn:
                for _ in range(size):
                    conn.execute(text("select 1"))

        thread = threading.Thread(target=work)
        thread.start()
        thread.join()

    with pytest.raises(QueryBudgetExceeded, match="1 at size 1, 4 at size 4"):
        assert_queries_do_not_grow(threaded, sizes=(1, 4))


def test_an_exception_in_fn_propagates() -> None:
    def broken(size: int) -> None:
        raise KeyError(size)

    with pytest.raises(KeyError):
        assert_queries_do_not_grow(broken)


@pytest.mark.parametrize(
    ("sizes", "error", "match"),
    [
        ((1,), ValueError, "at least two sizes"),
        ((), ValueError, "at least two sizes"),
        ((1, 1), ValueError, "different"),
        ((1, -1), ValueError, "1 or more"),
        ((0, 10), ValueError, "1 or more"),
        ((1, 2.5), TypeError, "must be an integer"),
        ((True, 2), TypeError, "must be an integer"),
        (10, TypeError, "iterable of integers"),
        ("12", TypeError, "iterable of integers"),
    ],
)
def test_bad_sizes_are_rejected(sizes: object, error: type, match: str) -> None:
    with pytest.raises(error, match=match):
        assert_queries_do_not_grow(lambda size: None, sizes=sizes)  # type: ignore[arg-type]


def test_bad_callables_are_rejected() -> None:
    with pytest.raises(TypeError, match="fn must be callable"):
        assert_queries_do_not_grow(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="setup must be None or callable"):
        assert_queries_do_not_grow(lambda x: None, setup=3)  # type: ignore[arg-type]


def test_a_coroutine_function_needs_the_async_variant() -> None:
    async def fn(size: int) -> None:
        return None

    async def setup(size: int) -> int:
        return size

    with warnings.catch_warnings():
        warnings.simplefilter("error")  # no "coroutine was never awaited"
        with pytest.raises(TypeError, match="fn returned an awaitable"):
            assert_queries_do_not_grow(fn)
        with pytest.raises(TypeError, match="setup returned an awaitable"):
            assert_queries_do_not_grow(lambda x: None, setup=setup)


def test_an_internal_error_is_not_a_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _engine()
    boom = RuntimeError("boom")
    monkeypatch.setattr(
        "pytest_queryguard.scaling.QueryLog._incomplete", lambda self: boom
    )

    def fn(size: int) -> None:
        with engine.connect() as conn:
            conn.execute(text("select 1"))

    with pytest.raises(RuntimeError, match="may be incomplete"):
        assert_queries_do_not_grow(fn)


def _no_statements(size: int) -> list[str]:
    return []  # a mock or a cache: nothing reaches the database


def test_no_statement_at_any_size_warns_with_the_causes() -> None:
    with pytest.warns(QueryGuardWarning) as record:
        logs = assert_queries_do_not_grow(_no_statements, sizes=(1, 10))
    assert [log.count for log in logs.values()] == [0, 0]
    assert len(record) == 1
    assert _ours(record).filename == __file__  # the caller's line, not the plugin's
    message = str(_ours(record).message)
    assert message.splitlines()[0] == (
        "queryguard: no SQL statement ran at any size (1, 10): "
        "there is nothing to compare"
    )
    assert "a mock or a fake" in message
    assert "a cache" in message
    assert "allow_empty=True" in message
    assert "allow_empty=False" in message


def test_no_statement_at_any_size_fails_with_allow_empty_false() -> None:
    with pytest.raises(QueryBudgetExceeded) as info:
        assert_queries_do_not_grow(_no_statements, sizes=(1, 10), allow_empty=False)
    message = str(info.value)
    assert message.startswith("queryguard: no SQL statement ran at any size")
    assert "allow_empty=True" in message
    assert "allow_empty=False" not in message
    assert message.splitlines()[-1].endswith(
        "/recipes-query-count-scaling.html#when-no-statement-runs"
    )


def test_no_statement_at_any_size_passes_with_allow_empty_true() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        logs = assert_queries_do_not_grow(_no_statements, allow_empty=True)
    assert [log.count for log in logs.values()] == [0, 0]


@pytest.mark.parametrize("allow_empty", [None, False, True])
def test_statements_at_some_size_are_not_empty(allow_empty: bool | None) -> None:
    engine = _engine()
    warm: list[int] = []

    def cached(size: int) -> None:
        if not warm:  # only the first size reaches the database
            with engine.connect() as conn:
                conn.execute(text("select 1"))
            warm.append(1)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        logs = assert_queries_do_not_grow(cached, allow_empty=allow_empty)
    assert [log.count for log in logs.values()] == [1, 0]


def test_only_transaction_control_at_every_size_is_empty() -> None:
    engine = _engine()

    def cached_in_a_savepoint(size: int) -> None:
        with engine.connect() as conn, conn.begin(), conn.begin_nested():
            pass  # SAVEPOINT and RELEASE, and the answer from a cache

    with pytest.warns(QueryGuardWarning, match="no SQL statement ran") as record:
        logs = assert_queries_do_not_grow(cached_in_a_savepoint)
    assert _ours(record).filename == __file__
    assert all(log.count > 0 for log in logs.values())


def test_allow_empty_does_not_hide_growth() -> None:
    engine = _engine()

    def per_row(size: int) -> None:
        with engine.connect() as conn:
            for _ in range(size):
                conn.execute(text("select 1"))

    with pytest.raises(QueryBudgetExceeded, match="1 at size 1, 3 at size 3"):
        assert_queries_do_not_grow(per_row, sizes=(1, 3), allow_empty=True)


def test_allow_empty_must_be_a_bool_or_none() -> None:
    with pytest.raises(TypeError, match="allow_empty must be True, False or None"):
        assert_queries_do_not_grow(_no_statements, allow_empty="yes")  # type: ignore[arg-type]


def test_async_no_statement_at_any_size() -> None:
    async def nothing(size: int) -> None:
        await asyncio.sleep(0)

    async def main() -> None:
        with pytest.warns(QueryGuardWarning, match="no SQL statement ran") as record:
            await assert_queries_do_not_grow_async(nothing)
        assert _ours(record).filename == __file__
        with pytest.raises(QueryBudgetExceeded, match="no SQL statement ran"):
            await assert_queries_do_not_grow_async(nothing, allow_empty=False)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            await assert_queries_do_not_grow_async(nothing, allow_empty=True)
        with pytest.raises(TypeError, match="allow_empty"):
            await assert_queries_do_not_grow_async(nothing, allow_empty=1)  # type: ignore[arg-type]

    asyncio.run(main())


def test_async_run_by_the_event_loop_warns_at_the_line_that_runs_it() -> None:
    async def nothing(size: int) -> None:
        await asyncio.sleep(0)

    with pytest.warns(QueryGuardWarning, match="no SQL statement ran") as record:
        asyncio.run(assert_queries_do_not_grow_async(nothing))
    assert _ours(record).filename == __file__


_ASYNC_SESSIONS: list[AsyncSession] = []


async def _close_async_sessions() -> None:
    while _ASYNC_SESSIONS:
        session = _ASYNC_SESSIONS.pop()
        await session.close()
        await session.bind.dispose()


async def _async_session(rows: int) -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session = async_sessionmaker(engine, expire_on_commit=False)()
    _ASYNC_SESSIONS.append(session)
    ids = range(1, rows + 1)
    session.add_all(Customer(id=i, name=f"customer {i}") for i in ids)
    session.add_all(Order(id=i, customer_id=i) for i in ids)
    await session.commit()
    session.expunge_all()
    return session


async def _names_in_a_loop(session: AsyncSession) -> list[str]:
    names = []
    for order in (await session.scalars(select(Order))).all():
        customer = await session.scalar(
            select(Customer).where(Customer.id == order.customer_id)
        )
        assert customer is not None
        names.append(customer.name)
    return names


async def _names_joined(session: AsyncSession) -> list[str]:
    query = select(Order).options(joinedload(Order.customer))
    return [order.customer.name for order in (await session.scalars(query)).all()]


def test_async_passes_and_fails() -> None:
    async def main() -> None:
        try:
            await check()
        finally:
            await _close_async_sessions()

    async def check() -> None:
        logs = await assert_queries_do_not_grow_async(
            _names_joined, sizes=(1, 6), setup=_async_session
        )
        assert [log.count for log in logs.values()] == [1, 1]
        with pytest.raises(QueryBudgetExceeded) as info:
            await assert_queries_do_not_grow_async(
                _names_in_a_loop, sizes=(1, 6), setup=_async_session
            )
        message = str(info.value)
        assert "2 at size 1, 7 at size 6" in message
        assert "ran 1 time at size 1, 6 times at size 6" in message
        assert "in _names_in_a_loop" in message

    asyncio.run(main())


def test_async_accepts_plain_functions() -> None:
    engine = _engine()

    def fn(size: int) -> None:
        with engine.connect() as conn:
            conn.execute(text("select 1"))

    async def main() -> dict[int, QueryLog]:
        return await assert_queries_do_not_grow_async(fn, setup=lambda size: size)

    logs = asyncio.run(main())
    assert [log.count for log in logs.values()] == [1, 1]


def test_in_a_pytest_run_the_failure_points_at_the_test(
    pytester: pytest.Pytester,
) -> None:
    pytester.makepyfile(
        test_rows="""
        from sqlalchemy import create_engine, text
        from pytest_queryguard import assert_queries_do_not_grow

        engine = create_engine("sqlite://")


        def per_row(size):
            with engine.connect() as conn:
                for _ in range(size):
                    conn.execute(text("select 1"))


        def test_rows():
            assert_queries_do_not_grow(per_row, sizes=(1, 3))
        """
    )
    result = pytester.runpytest("--tb=short", "-p", "no:randomly")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(
        [
            "test_rows.py:*: in test_rows",
            "    assert_queries_do_not_grow(per_row, sizes=(1, 3))",
            (
                "E   pytest_queryguard.QueryBudgetExceeded: queryguard: the number "
                "of statements grows with the size: 1 at size 1, 3 at size 3"
            ),
            "E     select 1",
            "E     ran 1 time at size 1, 3 times at size 3",
            "E     first at test_rows.py:10 in per_row",
            "E       called from test_rows.py:14 in test_rows",
        ]
    )
    assert "scaling.py" not in result.stdout.str()


def test_in_a_pytest_run_nothing_recorded_warns_at_the_test(
    pytester: pytest.Pytester,
) -> None:
    pytester.makepyfile(
        test_cached="""
        from pytest_queryguard import assert_queries_do_not_grow


        def test_cached():
            assert_queries_do_not_grow(lambda size: [], sizes=(1, 3))
        """
    )
    result = pytester.runpytest("-p", "no:randomly")
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(
        [
            (
                "*test_cached.py:5: QueryGuardWarning: queryguard: no SQL "
                "statement ran at any size (1, 3): there is nothing to compare"
            ),
        ]
    )
    result = pytester.runpytest(
        "-p", "no:randomly", "-W", "error::pytest_queryguard.QueryGuardWarning"
    )
    result.assert_outcomes(failed=1)
    output = result.stdout.str()
    assert "warnings.py" not in output
    assert "scaling.py" not in output


@pytest.mark.parametrize(
    ("mode", "allow_empty", "outcome"),
    [
        ("fail", "None", {"failed": 1}),
        ("FAIL ", "None", {"failed": 1}),
        ("off", "None", {"passed": 1}),
        ("warn", "None", {"passed": 1, "warnings": 1}),
        ("fail", "True", {"passed": 1}),
        ("off", "False", {"failed": 1}),
    ],
)
def test_queryguard_empty_growth_sets_the_default(
    pytester: pytest.Pytester, mode: str, allow_empty: str, outcome: dict[str, int]
) -> None:
    pytester.makeini(f"[pytest]\nqueryguard_empty_growth = {mode}\n")
    pytester.makepyfile(
        test_cached=f"""
        from pytest_queryguard import assert_queries_do_not_grow


        def test_cached():
            assert_queries_do_not_grow(lambda size: [], allow_empty={allow_empty})
        """
    )
    result = pytester.runpytest("-p", "no:randomly")
    result.assert_outcomes(**outcome)
    if "failed" in outcome:
        result.stdout.fnmatch_lines(
            ["*QueryBudgetExceeded: queryguard: no SQL statement ran at any size*"]
        )


def test_queryguard_empty_growth_rejects_a_bad_value(
    pytester: pytest.Pytester,
) -> None:
    pytester.makeini("[pytest]\nqueryguard_empty_growth = maybe\n")
    pytester.makepyfile("def test_nothing():\n    pass\n")
    result = pytester.runpytest("-p", "no:randomly")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(
        ["*queryguard_empty_growth must be one of off, warn, fail, got 'maybe'*"]
    )
