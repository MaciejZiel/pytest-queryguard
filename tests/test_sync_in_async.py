"""sync-in-async: a sync Session used inside a running event loop."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from pytest_queryguard import listeners, sync_in_async

MODELS = (Path(__file__).parent / "models.py").read_text()

APP = """
import asyncio

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from pytest_queryguard import ignore
from qgmodels import Customer, make_sync_session

session = make_sync_session()


async def list_customers():
    return session.scalars(select(Customer)).all()  # QG_LINE


async def list_twice():
    session.scalars(select(Customer)).all()
    session.execute(text("select 1"))


def sync_list():
    return session.scalars(select(Customer)).all()


async def in_thread():
    return await asyncio.to_thread(sync_list)


async def with_async_session():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with AsyncSession(engine) as s:
            await s.execute(text("select 1"))
            await s.run_sync(lambda sync: sync.execute(text("select 2")))
    finally:
        await engine.dispose()


async def sync_engine_in_run_sync():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with AsyncSession(engine) as s:
            await s.run_sync(lambda sync: audit())
    finally:
        await engine.dispose()


def audit():
    session.execute(text("select 3"))


async def ignored():
    with ignore("sync-in-async"):
        session.scalars(select(Customer)).all()
"""

SUITE = """
import asyncio

from sqlalchemy import select

import app_module
from qgmodels import Customer


def test_blocking():
    asyncio.run(app_module.list_customers())


def test_twice():
    asyncio.run(app_module.list_twice())


def test_no_loop():
    app_module.sync_list()


def test_thread():
    asyncio.run(app_module.in_thread())


def test_async_session():
    asyncio.run(app_module.with_async_session())


def test_run_sync():
    asyncio.run(app_module.sync_engine_in_run_sync())


def test_ignore_block():
    asyncio.run(app_module.ignored())


def test_test_code():
    async def main():
        app_module.session.scalars(select(Customer)).all()

    asyncio.run(main())
"""


@pytest.fixture
def project(pytester: pytest.Pytester) -> pytest.Pytester:
    pytest.importorskip("greenlet")
    pytest.importorskip("aiosqlite")
    pytester.makepyfile(qgmodels=MODELS, app_module=APP, test_app=SUITE)
    return pytester


def _line(path: Path) -> int:
    lines = path.read_text().splitlines()
    return next(n for n, text in enumerate(lines, start=1) if "# QG_LINE" in text)


def _run(project: pytest.Pytester, ini: str) -> pytest.RunResult:
    project.makeini(f"[pytest]\n{ini}\n")
    return project.runpytest_subprocess("-p", "no:cacheprovider", "-W", "default")


def test_off_by_default(project: pytest.Pytester) -> None:
    result = _run(project, "")
    result.assert_outcomes(passed=8)
    assert "sync-in-async" not in result.stdout.str()


def test_warn_reports_only_the_blocking_functions(project: pytest.Pytester) -> None:
    result = _run(project, "queryguard_sync_in_async = warn")
    result.assert_outcomes(passed=8)
    line = _line(project.path / "app_module.py")
    result.stdout.fnmatch_lines(
        [
            "*queryguard: sync database call in async code detected*",
            "*1 statement ran on a sync Session inside a running event loop*",
            f"*first at app_module.py:{line} in list_customers*",
            "*kind: sync-in-async  label: list_customers*",
            "*how-detection-works.html#sync-in-async*",
            "*fix: use AsyncSession / create_async_engine*",
        ]
    )
    result.stdout.fnmatch_lines(
        ["*2 statements ran on a sync Session*", "*label: list_twice*"]
    )
    # a sync engine inside AsyncSession.run_sync() blocks the loop too
    result.stdout.fnmatch_lines(["*first at app_module.py:* in audit*"])
    out = result.stdout.str()
    assert out.count("sync database call in async code detected") == 3
    for name in ("sync_list", "in_thread", "with_async_session", "ignored", "main"):
        assert f"label: {name}" not in out


def test_fail_fails_only_the_blocking_tests(project: pytest.Pytester) -> None:
    result = _run(project, "queryguard_sync_in_async = fail")
    result.assert_outcomes(passed=5, failed=3)
    result.stdout.fnmatch_lines(
        [
            "FAILED test_app.py::test_blocking*",
            "FAILED test_app.py::test_twice*",
            "FAILED test_app.py::test_run_sync*",
        ]
    )


def test_statements_past_the_event_cap_are_still_checked(
    project: pytest.Pytester,
) -> None:
    project.makepyfile(
        test_cap="""
import asyncio

import app_module
from pytest_queryguard import ignore


def test_capped():
    for _ in range(5):
        app_module.sync_list()
    asyncio.run(app_module.list_customers())


def test_capped_ignored():
    for _ in range(5):
        app_module.sync_list()
    with ignore("sync-in-async"):
        asyncio.run(app_module.list_customers())
"""
    )
    result = _run(
        project,
        "queryguard_sync_in_async = fail\nqueryguard_max_events = 2",
    )
    result.assert_outcomes(passed=6, failed=4)
    result.stdout.fnmatch_lines(["FAILED test_cap.py::test_capped -*"])
    assert "test_capped_ignored" not in result.stdout.str()


def test_fail_on_without_the_kind_only_warns(project: pytest.Pytester) -> None:
    result = _run(
        project,
        "queryguard_sync_in_async = fail\nqueryguard_fail_on = relationship-load",
    )
    result.assert_outcomes(passed=8)
    assert "label: list_customers" in result.stdout.str()


def test_an_ignore_pattern_leaves_the_function_out(project: pytest.Pytester) -> None:
    result = _run(
        project,
        "queryguard_sync_in_async = fail\n"
        "queryguard_ignore = sync-in-async list_customers",
    )
    result.assert_outcomes(passed=6, failed=2)
    result.stdout.fnmatch_lines(["FAILED test_app.py::test_twice*"])


FASTAPI_APP = """
from fastapi import FastAPI
from sqlalchemy import select

from qgmodels import Customer, make_sync_session

app = FastAPI()
session = make_sync_session()


@app.get("/async")
async def async_endpoint():
    return [c.name for c in session.scalars(select(Customer))]


@app.get("/sync")
def sync_endpoint():
    return [c.name for c in session.scalars(select(Customer))]
"""

FASTAPI_SUITE = """
from fastapi.testclient import TestClient

from fastapi_app import app


def test_async_endpoint():
    assert TestClient(app).get("/async").status_code == 200


def test_sync_endpoint():
    assert TestClient(app).get("/sync").status_code == 200
"""


def test_fastapi_async_endpoint_with_a_sync_session(
    pytester: pytest.Pytester,
) -> None:
    pytest.importorskip("fastapi")
    pytester.makepyfile(
        qgmodels=MODELS, fastapi_app=FASTAPI_APP, test_api=FASTAPI_SUITE
    )
    # see tests/test_async_and_fastapi.py (STARLETTE_HTTPX_FILTER)
    result = _run(
        pytester,
        "queryguard_sync_in_async = fail\n"
        "filterwarnings =\n"
        "    ignore:Using `httpx` with `starlette.testclient` is deprecated:UserWarning",
    )
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(
        [
            "FAILED test_api.py::test_async_endpoint*",
        ]
    )
    result.stdout.fnmatch_lines(["*label: async_endpoint*"])
    assert "label: sync_endpoint" not in result.stdout.str()


def test_the_check_is_one_global_off_switch() -> None:
    assert listeners.sync_in_async_check is None
    sync_in_async.enable()
    sync_in_async.enable()
    try:
        assert listeners.sync_in_async_check is sync_in_async._blocking
        sync_in_async.disable()
        assert listeners.sync_in_async_check is sync_in_async._blocking
    finally:
        sync_in_async.disable()
    assert listeners.sync_in_async_check is None
    sync_in_async.disable()  # one too many is ignored


class _Dialect:
    def __init__(self, is_async: bool) -> None:
        self.is_async = is_async


class _Conn:
    def __init__(self, is_async: bool) -> None:
        self.dialect = _Dialect(is_async)


def test_blocking_needs_a_running_loop_and_a_sync_driver() -> None:
    sync, async_ = _Conn(False), _Conn(True)
    assert not sync_in_async._blocking(sync)

    async def inside() -> tuple[bool, bool, bool]:
        here = sync_in_async._blocking(sync)
        elsewhere = await asyncio.to_thread(sync_in_async._blocking, sync)
        return here, elsewhere, sync_in_async._blocking(async_)

    assert asyncio.run(inside()) == (True, False, False)
