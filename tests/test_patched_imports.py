"""A test that patches ``importlib.import_module`` is measured like any other.

``monkeypatch`` undoes its patches after the test, so they are still there
when the measurement ends and the findings are built.
"""

from __future__ import annotations

from pathlib import Path

import pytest

MODELS = (Path(__file__).parent / "models.py").read_text()

SUITE = """
import importlib

import pytest
from sqlalchemy import select
from qgmodels import Order, make_sync_session


def refuse(*args, **kwargs):
    raise AssertionError("no imports here")


@pytest.fixture
def orders():
    with make_sync_session() as session:
        yield session.scalars(select(Order)).all()


def test_loop(orders, monkeypatch):
    monkeypatch.setattr(importlib, "import_module", refuse)
    for order in orders:
        order.customer.name
"""


def test_a_test_that_refuses_imports_is_still_measured(
    pytester: pytest.Pytester,
) -> None:
    pytester.makepyfile(qgmodels=MODELS, test_suite=SUITE)
    result = pytester.runpytest_subprocess(
        "--queryguard-mode=fail",
        "-o",
        "queryguard_unused_eager_load=warn",
        "-o",
        "queryguard_unused_columns=warn",
        "-o",
        "queryguard_cartesian_load=warn",
    )
    result.assert_outcomes(failed=1)
    result.stdout.no_fnmatch_line("*measurement stopped*")
    result.stdout.fnmatch_lines(["*Order.customer was lazy-loaded*"])
