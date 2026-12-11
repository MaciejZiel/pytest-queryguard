"""sync-in-async: a sync Session used inside a running event loop."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from pytest_queryguard import callsite, listeners, sync_in_async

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
            await s.run_sync(lambda sync: audit())  # QG_RUN_SYNC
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


def test_async_test_calls_a_sync_function():
    # an async test that sets up rows through a sync function of the
    # application: only the test's own loop waits
    async def main():
        app_module.sync_list()

    asyncio.run(main())
"""


@pytest.fixture
def project(pytester: pytest.Pytester) -> pytest.Pytester:
    pytest.importorskip("greenlet")
    pytest.importorskip("aiosqlite")
    pytester.makepyfile(qgmodels=MODELS, app_module=APP, test_app=SUITE)
    return pytester


def _line(path: Path, marker: str = "QG_LINE") -> int:
    lines = path.read_text().splitlines()
    return next(n for n, text in enumerate(lines, start=1) if f"# {marker}" in text)


def _run(project: pytest.Pytester, ini: str) -> pytest.RunResult:
    project.makeini(f"[pytest]\n{ini}\n")
    return project.runpytest_subprocess("-p", "no:cacheprovider", "-W", "default")


def test_off_by_default(project: pytest.Pytester) -> None:
    result = _run(project, "")
    result.assert_outcomes(passed=9)
    assert "sync-in-async" not in result.stdout.str()


def test_warn_reports_only_the_blocking_functions(project: pytest.Pytester) -> None:
    result = _run(project, "queryguard_sync_in_async = warn")
    result.assert_outcomes(passed=9)
    app = project.path / "app_module.py"
    line = _line(app)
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
    # a sync engine inside AsyncSession.run_sync() blocks the loop too: the
    # finding names the async function that awaited run_sync()
    run_sync = _line(app, "QG_RUN_SYNC")
    result.stdout.fnmatch_lines(
        [
            "*first at app_module.py:* in audit*",
            f"*in async function sync_engine_in_run_sync (app_module.py:{run_sync})*",
            "*label: sync_engine_in_run_sync*",
        ]
    )
    out = result.stdout.str()
    assert out.count("sync database call in async code detected") == 3
    for name in ("sync_list", "in_thread", "with_async_session", "ignored", "main"):
        assert f"label: {name}" not in out
    # the statement ran in the async function itself: no line of its own
    assert "in async function list_customers" not in out


def test_fail_fails_only_the_blocking_tests(project: pytest.Pytester) -> None:
    result = _run(project, "queryguard_sync_in_async = fail")
    result.assert_outcomes(passed=6, failed=3)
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
    result.assert_outcomes(passed=7, failed=4)
    result.stdout.fnmatch_lines(["FAILED test_cap.py::test_capped -*"])
    assert "test_capped_ignored" not in result.stdout.str()


def test_fail_on_without_the_kind_only_warns(project: pytest.Pytester) -> None:
    result = _run(
        project,
        "queryguard_sync_in_async = fail\nqueryguard_fail_on = relationship-load",
    )
    result.assert_outcomes(passed=9)
    assert "label: list_customers" in result.stdout.str()


def test_an_ignore_pattern_leaves_the_function_out(project: pytest.Pytester) -> None:
    result = _run(
        project,
        "queryguard_sync_in_async = fail\n"
        "queryguard_ignore = sync-in-async list_customers",
    )
    result.assert_outcomes(passed=7, failed=2)
    result.stdout.fnmatch_lines(["FAILED test_app.py::test_twice*"])


FASTAPI_APP = """
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, Depends, FastAPI
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, text
from starlette.middleware.base import BaseHTTPMiddleware

from qgmodels import Customer, make_sync_session

session = make_sync_session()


def get_one(customer_id):
    return session.scalar(select(Customer).where(Customer.id == customer_id))  # QG_GET_ONE


def create_tables():
    session.execute(text("select 'create'"))


@asynccontextmanager
async def lifespan(app):
    create_tables()
    session.execute(text("select 'startup'"))
    yield
    session.execute(text("select 'shutdown'"))


app = FastAPI(lifespan=lifespan)


class Audit(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if request.url.path == "/audited":
            session.execute(text("select 'audit'"))
        return await call_next(request)


app.add_middleware(Audit)


def current_user():
    return get_one(1)  # a sync dependency: FastAPI runs it in a worker thread


async def committing():
    yield session
    session.execute(text("select 'commit'"))


def loaded():
    session.expunge_all()
    return session.scalars(select(Customer)).all()


class OrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int


class CustomerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    orders: list[OrderOut]


@app.get("/async")
async def async_endpoint():
    return [c.name for c in session.scalars(select(Customer))]


@app.get("/sync")
def sync_endpoint():
    return [c.name for c in session.scalars(select(Customer))]


@app.get("/threadpool")
async def threadpool_endpoint():
    customers = await run_in_threadpool(lambda: session.scalars(select(Customer)).all())
    return [c.name for c in customers]


@app.get("/user")
async def user_endpoint(user=Depends(current_user)):
    return {"user": user.name, "other": get_one(2).name}  # QG_USER


@app.get("/background")
async def background_endpoint(tasks: BackgroundTasks):
    tasks.add_task(get_one, 3)
    return {}


@app.get("/audited")
def audited():
    return {}


@app.get("/committing")
def committing_endpoint(db=Depends(committing)):
    return {}


@app.get("/serialized", response_model=list[CustomerOut])  # QG_SERIALIZED
async def serialized(customers=Depends(loaded)):
    return customers  # FastAPI reads customer.orders after the endpoint returned


tutorial = FastAPI()


@tutorial.on_event("startup")
def on_startup():
    create_tables()


@tutorial.on_event("startup")
async def on_async_startup():
    session.execute(text("select 'async startup'"))


@tutorial.get("/")
def index():
    return {}
"""

FASTAPI_SUITE = """
import asyncio

import httpx
from fastapi.testclient import TestClient

import fastapi_app
from fastapi_app import app


def _get(path):
    with TestClient(app) as client:
        assert client.get(path).status_code == 200


def test_lifespan_and_def_endpoint():
    _get("/sync")


def test_tutorial_startup():
    with TestClient(fastapi_app.tutorial) as client:
        assert client.get("/").status_code == 200


def test_async_endpoint():
    _get("/async")


def test_threadpool():
    _get("/threadpool")


def test_user():
    _get("/user")


def test_background():
    _get("/background")


def test_middleware():
    _get("/audited")


def test_async_generator_dependency():
    _get("/committing")


def test_serialized():
    _get("/serialized")


@app.get("/from-test")
async def from_test():
    return {"name": fastapi_app.get_one(1).name}


def test_endpoint_of_the_test():
    # test code between the statement and the request: still blocks it
    _get("/from-test")


def test_async_client():
    async def main():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            assert (await c.get("/async")).status_code == 200
        fastapi_app.get_one(1)  # the test's own call: not reported

    asyncio.run(main())
"""


def test_fastapi_reports_only_what_blocks_a_request(
    pytester: pytest.Pytester,
) -> None:
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    pytester.makepyfile(
        qgmodels=MODELS, fastapi_app=FASTAPI_APP, test_api=FASTAPI_SUITE
    )
    app = pytester.path / "fastapi_app.py"
    # see tests/test_async_and_fastapi.py (STARLETTE_HTTPX_FILTER)
    result = _run(
        pytester,
        "queryguard_sync_in_async = fail\n"
        "filterwarnings =\n"
        "    ignore:Using `httpx` with `starlette.testclient` is deprecated:UserWarning",
    )
    result.assert_outcomes(passed=4, failed=7)
    result.stdout.fnmatch_lines(
        [
            "FAILED test_api.py::test_async_endpoint*",
            "FAILED test_api.py::test_user*",
            "FAILED test_api.py::test_middleware*",
            "FAILED test_api.py::test_async_generator_dependency*",
            "FAILED test_api.py::test_serialized*",
            "FAILED test_api.py::test_endpoint_of_the_test*",
            "FAILED test_api.py::test_async_client*",
        ],
        consecutive=True,
    )
    # an endpoint of test code is no async def of the application: the
    # helper of the application that ran the statement names the finding
    result.stdout.fnmatch_lines(
        [
            "*_ test_endpoint_of_the_test _*",
            "*first at fastapi_app.py:* in get_one",
            "*called from test_api.py:* in from_test",
            "*label: get_one",
        ]
    )
    out = result.stdout.str()
    # the lifespan, FastAPI's on_event("startup") handlers, worker threads
    # and the test's own call are not reported
    for name in (
        "create_tables",
        "lifespan",
        "on_startup",
        "on_async_startup",
        "sync_endpoint",
        "threadpool_endpoint",
        "background_endpoint",
        "current_user",
        "<unknown>",
    ):
        assert f"label: {name}" not in out
    for name in ("dispatch", "committing", "async_endpoint"):
        assert f"label: {name}" in out
    # get_one() only from the endpoint of test_endpoint_of_the_test
    assert out.count("label: get_one") == 1
    # a helper that a sync dependency ran first in a worker thread: the
    # statement that blocked has its own stack, and the finding names the
    # async endpoint that called the helper
    get_one, user = _line(app, "QG_GET_ONE"), _line(app, "QG_USER")
    result.stdout.fnmatch_lines(
        [
            "*_ test_user _*",
            "*1 statement ran on a sync Session inside a running event loop*",
            "*(blocking it: *",
            f"*first at fastapi_app.py:{get_one} in get_one",
            f"*called from fastapi_app.py:{user} in user_endpoint",
            f"*in async function user_endpoint (fastapi_app.py:{user})",
            "*label: user_endpoint",
        ]
    )
    assert "in current_user" not in out
    # lazy loads while FastAPI serialized the response, after the endpoint
    # returned: no line of the application on the stack, so the request's
    # endpoint names the finding
    serialized = _line(app, "QG_SERIALIZED")
    result.stdout.fnmatch_lines(
        [
            "*_ test_serialized _*",
            "*3 statements ran on a sync Session inside a running event loop*",
            "*(blocking it: *",
            "*first at <unknown location>",
            f"*in a request to serialized (fastapi_app.py:{serialized})",
            "*label: serialized",
        ]
    )


def test_the_check_is_one_global_off_switch() -> None:
    assert listeners.sync_in_async_check is None
    sync_in_async.enable()
    sync_in_async.enable()
    try:
        assert listeners.sync_in_async_check is sync_in_async._check
        sync_in_async.disable()
        assert listeners.sync_in_async_check is sync_in_async._check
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
    assert not sync_in_async._blocks_loop(sync)

    async def inside() -> tuple[bool, bool, bool, bool]:
        here = sync_in_async._blocks_loop(sync)
        elsewhere = await asyncio.to_thread(sync_in_async._blocks_loop, sync)
        # this coroutine is test code, of no request: nothing is reported
        reported = sync_in_async._check(sync) is not None
        return here, elsewhere, sync_in_async._blocks_loop(async_), reported

    test_code = callsite.TestCode()
    test_code.add_files([__file__])
    old = callsite.swap_test_code(test_code)
    try:
        assert asyncio.run(inside()) == (True, False, False, False)
    finally:
        callsite.swap_test_code(old)
