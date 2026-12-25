"""The plugin keeps no local of the application alive after a call.

A SQLAlchemy Session holds its objects weakly: once the application has let go
of an object, the next ``get()`` reads its row again. Were the frame of a call
kept, the test would get the old object back, with the old values.
"""

from __future__ import annotations

import io
import pdb  # noqa: T100
import sys
from pathlib import Path
from typing import Any

import pytest

from pytest_queryguard import callsite

from .conftest import INNER_ADDOPTS

pytestmark = pytest.mark.allow_nplusone

MODELS = (Path(__file__).parent / "models.py").read_text()

APP = """
from sqlalchemy import select
from qgmodels import Customer


def find(session, name):
    return session.scalars(select(Customer).where(Customer.name == name)).one()


def direct(session):
    customer = session.scalars(select(Customer).where(Customer.name == "customer 1")).one()
    session.scalars(select(Customer.id)).all()
    return customer.id


def nested(session):
    customer = find(session, "customer 1")
    find(session, "customer 2")
    return customer.id


async def awaited(session):
    customer = (
        await session.scalars(select(Customer).where(Customer.name == "customer 1"))
    ).one()
    await session.scalars(select(Customer.id))
    return customer.id
"""

TESTS = """
import asyncio
import pytest
import shop
from qgmodels import Base, Customer, make_sync_session
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool


@pytest.mark.parametrize("call", [shop.direct, shop.nested])
def test_sync(call):
    session = make_sync_session()
    key = call(session)
    assert not [o for o in session.identity_map.values() if o.id == key]


def test_async():
    async def run():
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as session:
            session.add(Customer(id=1, name="customer 1"))
            await session.commit()
            key = await shop.awaited(session)
            found = [o.id for o in session.sync_session.identity_map.values()]
        await engine.dispose()
        assert key == 1
        return found

    assert not asyncio.run(run())
"""


@pytest.mark.skipif(
    sys.implementation.name != "cpython", reason="objects go away with reference counts"
)
@pytest.mark.parametrize("option", ["off", "warn", "fail"])
def test_objects_of_the_application_are_released(
    pytester: Any, monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    monkeypatch.setenv("PYTEST_ADDOPTS", INNER_ADDOPTS)
    pytester.makepyfile(qgmodels=MODELS, shop=APP, test_shop=TESTS)
    pytester.makeini(f"[pytest]\nqueryguard_test_code = {option}\n")
    pytester.runpytest_subprocess("-q").assert_outcomes(passed=3)


def _marked(lines: list[int]) -> int:
    callsite._mark(sys._getframe())
    lines.append(1)
    lines.append(2)
    return 3


def _traced_lines(mark: bool) -> list[tuple[str, int]]:
    seen: list[tuple[str, int]] = []

    def trace(frame: Any, event: str, arg: Any) -> Any:
        if frame.f_code is not _marked.__code__:
            return None
        seen.append((event, frame.f_lineno))
        return trace

    old = sys.gettrace()
    sys.settrace(trace)
    try:
        if mark:
            _marked([])
        else:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(callsite, "_mark", lambda frame: None)
                _marked([])
    finally:
        sys.settrace(old)
    return seen


def test_a_trace_function_still_gets_every_line_of_a_marked_frame() -> None:
    lines = _traced_lines(mark=True)
    assert lines == _traced_lines(mark=False)
    assert [event for event, _ in lines] == ["call", *["line"] * 4, "return"]


def test_pdb_steps_out_into_a_marked_frame() -> None:
    commands = io.StringIO("return\nnext\nnext\np 'in the caller', done\ncontinue\n")
    output = io.StringIO()
    debugger = pdb.Pdb(stdin=commands, stdout=output, nosigint=True, readrc=False)
    old = sys.gettrace()

    def callee() -> None:
        debugger.set_trace()

    def caller() -> None:
        callsite._mark(sys._getframe())
        callee()
        done = 1
        done += 1

    try:
        caller()
    finally:
        sys.settrace(old)
    assert "('in the caller', 1)" in output.getvalue()
