"""--queryguard-report names loops with too few runs to be reported."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pytest_queryguard import near, plugin
from tests.conftest import INNER_ADDOPTS

pytestmark = pytest.mark.allow_nplusone

APP = """
from qgmodels import Customer, Order
from sqlalchemy import select


def load(session, ids):
    return [
        session.scalars(select(Customer).where(Customer.id == i)).all() for i in ids
    ]


def same(session, n):
    for _ in range(n):
        session.scalars(select(Customer).where(Customer.id == 1)).all()


def chunks(session):
    for ids in (range(60), range(60, 120), range(120, 130)):
        session.scalars(select(Customer).where(Customer.id.in_(ids))).all()


def lazy(session):
    return [order.customer.name for order in session.scalars(select(Order))]


def one(session, i):
    return session.scalars(select(Order).where(Order.id == i)).all()
"""
HEAD = "possible loops with too few runs to be reported (pytest -o queryguard_small_repeat_threshold=2 reports them):"
IMPORTS = """
import pytest
from sqlalchemy import select

import app
from pytest_queryguard import ignore
from qgmodels import Customer, make_sync_session
"""
THREE = """
def test_three():
    app.load(make_sync_session(), [1, 2, 3])
"""


def _line(count: int, test: str, limit: int = 5) -> str:
    return f"  {count} runs at app.py:7 in load, below the limit of {limit}  (test_a.py::{test})"


@pytest.fixture
def project(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> pytest.Pytester:
    monkeypatch.setenv("PYTEST_ADDOPTS", INNER_ADDOPTS)  # test code: off
    models = (Path(__file__).parent / "models.py").read_text()
    pytester.makepyfile(qgmodels=models, app=APP)
    return pytester


def _run(project: pytest.Pytester, tests: str, *args: str) -> list[str]:
    """The near-miss lines of a run of ``tests``."""
    project.makepyfile(test_a=IMPORTS + tests)
    return _lines(project.runpytest("--queryguard-report", *args))


def _lines(result: pytest.RunResult) -> list[str]:
    result.stdout.no_fnmatch_line("*QueryGuardInternalWarning*")
    result.stdout.fnmatch_lines(["*= queryguard report =*"])
    return [
        line for line in result.outlines if line == HEAD or "below the limit" in line
    ]


def test_a_loop_of_three_is_named(project: pytest.Pytester) -> None:
    assert _run(project, THREE) == [HEAD, _line(3, "test_three")]
    # what the heading says is true
    project.runpytest("-o", "queryguard_small_repeat_threshold=2").assert_outcomes(
        failed=1
    )


def test_a_place_has_one_line_with_the_most_runs(project: pytest.Pytester) -> None:
    tests = """
@pytest.mark.parametrize("n", [2, 4, 3])
def test_n(n):
    app.load(make_sync_session(), range(n))


def test_z():
    app.load(make_sync_session(), range(4))
"""
    assert _run(project, tests) == [HEAD, _line(4, "test_n[4]")]


@pytest.mark.parametrize(
    "tests",
    [
        "def test_same():\n    app.same(make_sync_session(), 4)\n",
        "def test_chunks():\n    app.chunks(make_sync_session())\n",
        "def test_once():\n    app.load(make_sync_session(), [1])\n",
        # reported already: here, and by the other test
        "def test_five():\n    app.load(make_sync_session(), range(5))\n",
        "def test_five():\n    app.load(make_sync_session(), range(5))\n" + THREE,
        "def test_lazy():\n    app.lazy(make_sync_session())\n",
        # the loop is the test's
        """
def test_inline():
    session = make_sync_session()
    for i in range(3):
        session.scalars(select(Customer).where(Customer.id == i)).all()
""",
        """
def test_calls():
    session = make_sync_session()
    for i in range(3):
        app.one(session, i)
""",
        # ignored
        "@pytest.mark.allow_nplusone" + THREE,
        '@pytest.mark.queryguard_ignore(kind="repeated-statement")' + THREE,
        """
def test_block():
    with ignore("repeated-statement"):
        app.load(make_sync_session(), range(3))
""",
        """
def test_block_over_five():
    session = make_sync_session()
    with ignore("repeated-statement"):
        app.load(session, range(5))
""",
    ],
    ids=[
        "same-parameters",
        "chunks",
        "one-run",
        "reported",
        "reported-by-another-test",
        "lazy-load",
        "loop-in-the-test",
        "calls-in-a-loop-of-the-test",
        "allow_nplusone",
        "marker",
        "block",
        "block-over-the-limit",
    ],
)
def test_no_line(project: pytest.Pytester, tests: str) -> None:
    assert _run(project, tests) == []


def test_an_ini_pattern_and_the_mode_are_respected(project: pytest.Pytester) -> None:
    ignored = "queryguard_ignore=repeated-statement * function=load"
    assert _run(project, THREE, "-o", ignored) == []
    assert _run(project, THREE, "--queryguard-mode=off") == []
    assert _run(project, THREE, "--queryguard-mode=warn") == [
        HEAD,
        _line(3, "test_three"),
    ]


def test_a_pattern_used_only_by_a_near_miss_stays_stale(
    project: pytest.Pytester,
) -> None:
    project.makepyfile(test_a=IMPORTS + THREE)
    ignored = "queryguard_ignore=repeated-statement * function=load"
    result = project.runpytest("--queryguard-report", "-o", ignored)
    result.stdout.fnmatch_lines(["*queryguard: stale ignores*"])


def test_the_limit_is_the_one_in_force(project: pytest.Pytester) -> None:
    small = "queryguard_small_repeat_threshold={}"
    assert _run(project, THREE, "-o", small.format(4)) == [
        HEAD,
        _line(3, "test_three", 4),
    ]
    assert _run(project, THREE, "-o", small.format(3)) == []
    assert _run(project, THREE, "-o", "queryguard_repeat_threshold=2") == []


def test_test_code_counts_with_fail(project: pytest.Pytester) -> None:
    tests = """
def test_inline():
    session = make_sync_session()
    for i in range(3):
        session.scalars(select(Customer).where(Customer.id == i)).all()
"""
    lines = _run(project, tests, "-o", "queryguard_test_code=fail")
    assert len(lines) == 2
    assert lines[1].startswith("  3 runs at test_a.py:")


def test_a_baselined_statement_has_no_line(project: pytest.Pytester) -> None:
    five = "def test_five():\n    app.load(make_sync_session(), range(5))\n"
    update = ("--queryguard-baseline=qg.json", "--queryguard-update-baseline")
    assert _run(project, five + THREE, *update) == []
    assert _run(project, five + THREE, update[0]) == []
    # also when the test that has the finding does not run
    assert _run(project, five + THREE, update[0], "-k", "three") == []


def test_dropped_events_give_no_count(project: pytest.Pytester) -> None:
    assert _run(project, THREE, "-o", "queryguard_max_events=2") == []


def test_the_files_do_not_change(project: pytest.Pytester) -> None:
    project.makepyfile(test_a=IMPORTS + THREE)
    files = []
    for flag in ((), ("--queryguard-report",)):
        project.runpytest(
            "--queryguard-json=out.json",
            "--queryguard-sarif=out.sarif",
            "--queryguard-baseline=qg.json",
            "--queryguard-update-baseline",
            *flag,
        ).assert_outcomes(passed=1)
        counts = json.loads((project.path / "out.json").read_text())
        for entry in counts["tests"].values():
            entry.pop("db_time")
        texts = [(project.path / n).read_text() for n in ("out.sarif", "qg.json")]
        files.append((counts, *texts))
    assert files[0] == files[1]


def test_nothing_is_computed_without_the_flag(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    real = plugin._note_near_misses
    monkeypatch.setattr(
        plugin, "_note_near_misses", lambda *a: calls.append(a) or real(*a)
    )
    project.makepyfile(test_a=IMPORTS + THREE)
    result = project.runpytest()
    result.stdout.no_fnmatch_line("*possible loops*")
    assert calls == []
    project.runpytest("--queryguard-report")
    assert len(calls) == 1


def test_xdist_writes_the_same_lines(project: pytest.Pytester) -> None:
    pytest.importorskip("xdist")
    tests = """
@pytest.mark.parametrize("n", [2, 4, 3, 1])
def test_n(n):
    app.load(make_sync_session(), range(n))
"""
    project.makepyfile(test_a=IMPORTS + tests, test_b=IMPORTS + tests)
    lines = []
    for args in ((), ("-n", "2"), ("-n", "2", "--dist", "each")):
        lines.append(_lines(project.runpytest_subprocess("--queryguard-report", *args)))
    assert lines[0] == [HEAD, _line(4, "test_n[4]")]
    assert lines[1] == lines[2] == lines[0]


def test_ten_places_and_a_count_of_the_rest() -> None:
    found: near.NearMisses = {}
    for n in range(12):
        near.add(found, (f"m{n:02}.py", 1, "f", "SELECT a"), 2 + (n == 11), "t")
        near.add(found, (f"m{n:02}.py", 1, "f", "SELECT b"), 2, "t")
    lines = near.lines(found, 5, lambda label, file, function: False)
    assert len(lines) == 12
    assert lines[1] == "  3 runs at m11.py:1 in f, below the limit of 5  (t)"
    assert lines[2].startswith("  2 runs at m00.py:1 ")
    assert lines[-1] == "  and 2 more"


def test_a_parameter_without_a_repr_leaves_the_findings_alone(
    project: pytest.Pytester,
) -> None:
    project.makepyfile(
        app="""
        from sqlalchemy import Integer, literal, select
        from sqlalchemy.types import TypeDecorator


        class Odd(int):
            def __repr__(self):
                raise RuntimeError("no repr")


        class OddType(TypeDecorator):
            impl = Integer
            cache_ok = True

            def process_bind_param(self, value, dialect):
                return Odd(value)


        def odd(session):
            for i in range(3):
                session.scalar(select(literal(i, OddType())))


        def loop(session):
            from qgmodels import Customer

            for i in range(6):
                session.scalars(select(Customer).where(Customer.id == i)).all()
        """,
        test_a="""
        import app
        from qgmodels import make_sync_session


        def test_first():
            session = make_sync_session()
            app.odd(session)
            app.loop(session)


        def test_second():
            app.loop(make_sync_session())
        """,
    )
    for options in ((), ("--queryguard-report",)):
        result = project.runpytest(*options)
        result.assert_outcomes(failed=2)
        result.stdout.no_fnmatch_line("*disabled itself*")


def test_an_error_while_looking_for_near_misses_leaves_the_findings_alone(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(near, "add_findings", broken)
    project.makepyfile(
        app=APP,
        test_a=IMPORTS
        + THREE
        + """
def test_six():
    app.load(make_sync_session(), range(6))
""",
    )
    result = project.runpytest("--queryguard-report")
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.no_fnmatch_line("*disabled itself*")
