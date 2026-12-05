"""sync_in_async: a sync Session used inside a running event loop, per request."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import literal_column, select
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import Session

from pytest_queryguard import app as queryguard
from pytest_queryguard import ignore
from pytest_queryguard.app import QueryGuardASGI, RequestReport, Settings

from .conftest import CUSTOMERS, Customer

KIND = "sync-in-async"


def _app(engine: Engine, async_engine: AsyncEngine | None = None) -> FastAPI:
    app = FastAPI()

    @app.get("/blocking")
    async def blocking_endpoint() -> int:
        with Session(engine) as s:
            return len(s.scalars(select(Customer)).all())

    @app.get("/in-thread")
    def thread_endpoint() -> int:  # FastAPI runs it in a worker thread
        with Session(engine) as s:
            return len(s.scalars(select(Customer)).all())

    @app.get("/ignored")
    async def ignored_endpoint() -> int:
        with ignore(KIND), Session(engine) as s:
            return len(s.scalars(select(Customer)).all())

    if async_engine is not None:

        @app.get("/async-session")
        async def async_endpoint() -> int:
            async with AsyncSession(async_engine) as s:
                return len((await s.scalars(select(Customer))).all())

    return app


def _get(app: FastAPI, path: str, **options: object) -> RequestReport:
    middleware = QueryGuardASGI(app, panel=True, report=[], **options)
    with TestClient(middleware) as client:
        assert client.get(path).status_code == 200
    (report,) = middleware.reports
    return report


def test_sync_session_in_async_endpoint_is_reported(watched: Engine) -> None:
    report = _get(_app(watched), "/blocking", sync_in_async="on")
    assert report.statement_count == 1
    (finding,) = report.findings
    assert (finding.kind, finding.label, finding.function, finding.count) == (
        KIND,
        "blocking_endpoint",
        "blocking_endpoint",
        1,
    )
    assert finding.file == "tests/inapp/test_sync_in_async.py"
    assert "inside a running event loop" in report.message
    # The panel's JSON shows it like any other kind.
    (shown,) = report.to_dict()["findings"]
    assert (shown["kind"], shown["label"]) == (KIND, "blocking_endpoint")


def test_off_by_default(watched: Engine) -> None:
    assert Settings().sync_in_async == "off"
    report = _get(_app(watched), "/blocking")
    assert report.statement_count == 1
    assert report.findings == ()


def test_async_session_is_not_reported(
    watched: Engine, async_engine: AsyncEngine
) -> None:
    queryguard.watch(async_engine)
    try:
        report = _get(_app(watched, async_engine), "/async-session", sync_in_async="on")
    finally:
        asyncio.run(async_engine.dispose())
    assert report.statement_count == 1
    assert report.findings == ()


def test_sync_endpoint_in_a_worker_thread_is_not_reported(watched: Engine) -> None:
    report = _get(_app(watched), "/in-thread", sync_in_async="on")
    assert report.statement_count == 1  # counted for the request, not blocking
    assert report.findings == ()


def test_an_ignore_block_leaves_it_out(watched: Engine) -> None:
    report = _get(_app(watched), "/ignored", sync_in_async="on")
    assert report.statement_count == 1
    assert report.findings == ()


def test_min_db_time_skips_it_with_the_other_rules(watched: Engine) -> None:
    report = _get(_app(watched), "/blocking", sync_in_async="on", min_db_time=60.0)
    assert report.findings == ()


def test_concurrent_requests_keep_their_own_findings(
    watched: Engine, async_engine: AsyncEngine
) -> None:
    """Three requests in flight at once: each report has only its own statements.

    The endpoints wait for each other, so every request runs its statements
    while the others are still open.
    """
    queryguard.watch(async_engine)
    app = FastAPI()
    started = {name: asyncio.Event() for name in ("once", "twice", "clean")}

    async def all_started(name: str) -> None:
        started[name].set()
        await asyncio.wait_for(
            asyncio.gather(*(e.wait() for e in started.values())), timeout=10
        )

    @app.get("/once")
    async def blocks_once() -> int:
        with Session(watched) as s:
            s.execute(select(literal_column("1")))
            await all_started("once")
        return 1

    @app.get("/twice")
    async def blocks_twice() -> int:
        await all_started("twice")
        with Session(watched) as s:
            s.execute(select(literal_column("2")))
            await asyncio.sleep(0)  # let the other requests run in between
            s.execute(select(literal_column("3")))
        return 2

    @app.get("/clean")
    async def no_blocking() -> int:
        async with AsyncSession(async_engine) as s:
            await s.execute(select(literal_column("4")))
            await all_started("clean")
            await s.execute(select(literal_column("5")))
        return 3

    middleware = QueryGuardASGI(app, panel=True, report=[], sync_in_async="on")

    async def main() -> None:
        transport = httpx.ASGITransport(app=middleware)
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                responses = await asyncio.gather(
                    *(client.get(f"/{name}") for name in started)
                )
                assert [r.status_code for r in responses] == [200] * 3
        finally:
            await async_engine.dispose()

    asyncio.run(main())
    reports = {r.path: r for r in middleware.reports}
    assert sorted(reports) == ["/clean", "/once", "/twice"]
    assert reports["/once"].statement_count == 1
    assert [(f.label, f.count) for f in reports["/once"].findings] == [
        ("blocks_once", 1)
    ]
    assert reports["/twice"].statement_count == 2
    assert [(f.label, f.count) for f in reports["/twice"].findings] == [
        ("blocks_twice", 2)
    ]
    assert reports["/clean"].statement_count == 2
    assert reports["/clean"].findings == ()


def test_track_block_in_async_code(watched: Engine) -> None:
    async def job() -> RequestReport:
        async with queryguard.track("job", report=[], sync_in_async="on") as report:
            with Session(watched) as s:
                s.scalars(select(Customer)).all()
                s.scalars(select(Customer).limit(CUSTOMERS)).all()
        return report

    report = asyncio.run(job())
    assert [(f.kind, f.label, f.count) for f in report.findings] == [(KIND, "job", 2)]


def test_setting_is_checked() -> None:
    with pytest.raises(ValueError, match="sync_in_async must be one of off, on"):
        Settings(sync_in_async="warn")
