"""Each request a test sends through a test client is a unit of its own.

The repetition across the requests of a test (sent from separate lines or
from a loop of the test) is no N+1 of the application, whatever thread or
task runs the request: Starlette's TestClient (its portal thread), a plain
``def`` endpoint (the thread pool), a ``BaseHTTPMiddleware`` (a task of its
own). An N+1 inside one request is reported as before.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pytest_queryguard import collector

# pytester runs sessions in-process, so the outer plugin sees their queries too.
pytestmark = pytest.mark.allow_nplusone

MODELS = (Path(__file__).parent / "models.py").read_text()

APP = """
from fastapi import BackgroundTasks, Depends, FastAPI
from fastapi.responses import StreamingResponse
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.base import BaseHTTPMiddleware

from qgmodels import Base, Customer, Order, make_sync_session

Sessions = sessionmaker(make_sync_session().get_bind())
ORDERS = (10, 11, 20, 21, 30, 31)


def file_sessions(path):
    # Sessions on a seeded SQLite file: a connection per checkout, so
    # concurrent requests do not share one (also with QUERYGUARD_TEST_DB_URL)
    engine = create_engine(
        f"sqlite:///{path}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for c in range(1, 4):
            customer = Customer(id=c, name=f"customer {c}")
            customer.orders = [Order(id=c * 10 + o) for o in range(2)]
            session.add(customer)
        session.commit()
    return sessionmaker(engine)


def look_up_all():
    with Sessions() as session:
        for order_id in ORDERS:
            session.get(Order, order_id)  # QG_TASK


def make_app(middleware=False, sessions=Sessions):
    app = FastAPI()

    def get_session():
        with sessions() as session:
            yield session

    if middleware:

        async def passthrough(request, call_next):
            return await call_next(request)

        app.add_middleware(BaseHTTPMiddleware, dispatch=passthrough)

    @app.get("/async/{order_id}")
    async def order_async(order_id: int, session: Session = Depends(get_session)):
        return {"customer": session.get(Order, order_id).customer.name}

    @app.get("/sync/{order_id}")
    def order_sync(order_id: int, session: Session = Depends(get_session)):
        return {"customer": session.get(Order, order_id).customer.name}

    @app.get("/orders")
    def orders(session: Session = Depends(get_session)):
        return [
            order.customer.name  # QG_LAZY
            for order in session.scalars(select(Order))
        ]

    @app.get("/stream")
    def stream():
        def parts():
            with Sessions() as session:
                for order_id in ORDERS:
                    yield str(session.get(Order, order_id).id)  # QG_STREAM

        return StreamingResponse(parts())

    @app.get("/later")
    def later(tasks: BackgroundTasks):
        tasks.add_task(look_up_all)
        return {}

    return app
"""

TESTS = """
import asyncio

import httpx
from fastapi.testclient import TestClient

from app_module import ORDERS, file_sessions, make_app


def async_client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


def test_testclient_lines():
    client = TestClient(make_app())
    assert client.get("/async/10").status_code == 200
    assert client.get("/async/11").status_code == 200
    assert client.get("/async/20").status_code == 200
    assert client.get("/async/21").status_code == 200
    assert client.get("/async/30").status_code == 200
    assert client.get("/async/31").status_code == 200


def test_testclient_loop():
    with TestClient(make_app()) as client:
        for order_id in ORDERS:
            assert client.get(f"/sync/{order_id}").status_code == 200


def test_async_client_def_endpoint():
    async def main():
        async with async_client(make_app()) as client:
            for order_id in ORDERS:
                (await client.get(f"/sync/{order_id}")).raise_for_status()

    asyncio.run(main())


def test_base_http_middleware():
    async def main():
        async with async_client(make_app(middleware=True)) as client:
            for order_id in ORDERS:
                (await client.get(f"/async/{order_id}")).raise_for_status()

    asyncio.run(main())


def test_concurrent_requests(tmp_path):
    sessions = file_sessions(tmp_path / "db.sqlite")

    async def main():
        app = make_app(middleware=True, sessions=sessions)
        async with async_client(app) as client:
            responses = await asyncio.gather(
                *(client.get(f"/sync/{order_id}") for order_id in ORDERS)
            )
        assert all(r.status_code == 200 for r in responses)

    try:
        asyncio.run(main())
    finally:
        sessions.kw["bind"].dispose()


def test_lazy_loads_in_one_request():
    async def main():
        async with async_client(make_app(middleware=True)) as client:
            (await client.get("/orders")).raise_for_status()

    asyncio.run(main())


def test_testclient_lazy_loads_in_one_request():
    assert TestClient(make_app()).get("/orders").status_code == 200


def test_streamed_body():
    assert TestClient(make_app(middleware=True)).get("/stream").text


def test_background_task():
    assert TestClient(make_app()).get("/later").status_code == 200
"""

PASSING = (
    "test_testclient_lines",
    "test_testclient_loop",
    "test_async_client_def_endpoint",
    "test_base_http_middleware",
    "test_concurrent_requests",
)

# Starlette 1.x warns on import of its TestClient when httpx (rather than
# httpx2) is installed; see test_async_and_fastapi.py.
STARLETTE_HTTPX_FILTER = (
    "[pytest]\n"
    "filterwarnings =\n"
    "    ignore:Using `httpx` with `starlette.testclient` is deprecated:UserWarning\n"
)


def _line(path: Path, marker: str) -> int:
    lines = [
        n
        for n, text in enumerate(path.read_text().splitlines(), start=1)
        if marker in text
    ]
    assert len(lines) == 1
    return lines[0]


@pytest.fixture
def project(pytester: pytest.Pytester) -> pytest.Pytester:
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    pytester.makepyfile(qgmodels=MODELS, app_module=APP, test_a=TESTS)
    pytester.makeini(STARLETTE_HTTPX_FILTER)
    return pytester


@pytest.mark.parametrize("test_code", ["off", "fail"])
def test_requests_of_a_test_are_units_of_their_own(
    project: pytest.Pytester, test_code: str
) -> None:
    # with test_code = fail too: a loop of the test over requests is not
    # counted as the test code's repetition either, it is no repetition
    result = project.runpytest(
        "-p", "no:randomly", "-o", f"queryguard_test_code={test_code}"
    )
    result.assert_outcomes(passed=5, failed=4)
    out = result.stdout.str()
    for name in PASSING:
        assert f"FAILED test_a.py::{name} " not in out
    app = project.path / "app_module.py"
    result.stdout.fnmatch_lines_random(
        [
            "FAILED test_a.py::test_lazy_loads_in_one_request *",
            "FAILED test_a.py::test_testclient_lazy_loads_in_one_request *",
            "FAILED test_a.py::test_streamed_body *",
            "FAILED test_a.py::test_background_task *",
            f"*first at app_module.py:{_line(app, 'QG_LAZY')} in orders",
            f"*first at app_module.py:{_line(app, 'QG_STREAM')} in parts",
            f"*first at app_module.py:{_line(app, 'QG_TASK')} in look_up_all",
        ]
    )


def test_strict_mode_does_not_raise_across_requests(project: pytest.Pytester) -> None:
    result = project.runpytest(
        "-p", "no:randomly", "--queryguard-strict", "-k", "testclient_loop or lines"
    )
    result.assert_outcomes(passed=2)


def test_scope_session_still_counts_each_session(project: pytest.Pytester) -> None:
    # the Session of each request is its own scope, as before; the N+1 of
    # one Session inside a request is still reported
    result = project.runpytest("-p", "no:randomly", "-o", "queryguard_scope=session")
    result.assert_outcomes(passed=5, failed=4)


FLASK_APP = """
from flask import Flask
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from qgmodels import Order, make_sync_session

Sessions = sessionmaker(make_sync_session().get_bind())
app = Flask(__name__)


@app.get("/orders/<int:order_id>")
def order(order_id):
    with Sessions() as session:
        return {"customer": session.get(Order, order_id).customer.name}


@app.get("/orders")
def orders():
    with Sessions() as session:
        return [
            order.customer.name  # QG_LAZY
            for order in session.scalars(select(Order))
        ]
"""


def test_flask_test_client(pytester: pytest.Pytester) -> None:
    pytest.importorskip("flask")
    pytester.makepyfile(qgmodels=MODELS, flaskapp=FLASK_APP)
    pytester.makepyfile(
        test_a="""
from flaskapp import app


def test_loop():
    client = app.test_client()
    for order_id in (10, 11, 20, 21, 30, 31):
        assert client.get(f"/orders/{order_id}").status_code == 200


def test_one_request():
    assert app.test_client().get("/orders").status_code == 200
"""
    )
    result = pytester.runpytest("-p", "no:randomly")
    result.assert_outcomes(passed=1, failed=1)
    line = _line(pytester.path / "flaskapp.py", "QG_LAZY")
    result.stdout.fnmatch_lines(
        [
            f"*first at flaskapp.py:{line} in orders",
            "FAILED test_a.py::test_one_request *",
        ]
    )


def test_in_request_scopes() -> None:
    assert collector.in_request(7) == 7  # outside a request: the scope itself
    token = collector.begin_request()
    assert token is not None
    try:
        assert collector.begin_request() is None  # nested: the outer request
        scope = collector.in_request(7)
        assert isinstance(scope, collector.InRequest)
        assert collector.in_request(7) is scope  # one per Session and request
        assert collector.in_request(None) is not scope
        assert collector.boundary(scope) == scope.request
        assert collector.boundary(collector.in_request(None)) == scope.request
        test = collector.QueryCollector()
        assert test.unit_of(scope) == (scope.request, None)
    finally:
        collector.end_request(token)
    assert collector.current_request() is None
    other = collector.begin_request()
    try:
        assert collector.boundary(collector.in_request(7)) != scope.request
    finally:
        collector.end_request(other)


def test_strict_units_of_a_session_that_turns_out_shared() -> None:
    # strict mode: a Session's parents join the shared unit, in each request
    test = collector.QueryCollector()
    group = collector.StrictGroup()
    test.strict_groups[("Order.customer", "line", None)] = group
    group.units = {5: {"a"}, (1, 5): {"b"}, (1, 6): {"c"}, (2, 5): {"d"}}
    test._join_shared(5)
    assert group.units == {
        None: {"a"},
        (1, None): {"b"},
        (1, 6): {"c"},
        (2, None): {"d"},
    }


def test_a_framework_imported_in_the_test_body(project: pytest.Pytester) -> None:
    # a new process, where nothing imported Starlette before the first test:
    # the import in its body is patched as it runs, so that test is covered
    project.makepyfile(
        test_a="""
ORDERS = (10, 11, 20, 21, 30, 31)


def test_first():
    from fastapi.testclient import TestClient
    from app_module import make_app

    client = TestClient(make_app())
    for order_id in ORDERS:
        assert client.get(f"/sync/{order_id}").status_code == 200


def test_second():
    from fastapi.testclient import TestClient
    from app_module import make_app

    client = TestClient(make_app())
    for order_id in ORDERS:
        assert client.get(f"/sync/{order_id}").status_code == 200
"""
    )
    result = project.runpytest_subprocess("-p", "no:randomly", "-p", "no:cacheprovider")
    result.assert_outcomes(passed=2)


def test_a_wsgi_file_wrapper_is_returned_as_is() -> None:
    # Flask's send_file returns the server's file wrapper: a server that
    # checks for it (sendfile) or for len() still sees it while measuring
    pytest.importorskip("flask")
    from flask import Flask, send_file
    from werkzeug.test import EnvironBuilder
    from werkzeug.wsgi import FileWrapper

    from pytest_queryguard import record_queries, routes

    app = Flask(__name__)

    @app.get("/file")
    def file():  # type: ignore[no-untyped-def]
        return send_file(__file__)

    routes.install_requests()
    environ = EnvironBuilder(path="/file").get_environ()
    environ["wsgi.file_wrapper"] = FileWrapper
    with record_queries():
        result = app(environ, lambda status, headers, exc_info=None: None)
    try:
        assert isinstance(result, FileWrapper)
    finally:
        result.close()
