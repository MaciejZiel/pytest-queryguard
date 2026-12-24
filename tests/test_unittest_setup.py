"""unittest's ``setUp()``, ``tearDown()`` and cleanups are not measured.

As a pytest test's fixtures: only the test method is, unless
``queryguard_measure_unittest_setup = true``. The Django runner's side is in
tests/django_project/test_runner.py.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from typing import Any

import pytest

from pytest_queryguard import collector as collectors
from pytest_queryguard.collector import QueryCollector
from pytest_queryguard.unittest_setup import SetUpPause

# pytester runs sessions in-process, so the outer plugin sees their queries too.
pytestmark = pytest.mark.allow_nplusone

MODELS = (Path(__file__).parent / "models.py").read_text()

# the application: a loop that is an N+1 wherever it runs
SHOP = """
from qgmodels import Order


def customer_names(session):
    return [order.customer.name for order in session.query(Order).all()]
"""

CASES = """
import unittest

from qgmodels import Customer, make_sync_session
from shop import customer_names


class LoopInSetUp(unittest.TestCase):
    def setUp(self):
        self.session = make_sync_session()
        customer_names(self.session)

    def test_one_query(self):
        self.session.get(Customer, 1)


class LoopInTheTest(unittest.TestCase):
    def setUp(self):
        self.session = make_sync_session()

    def test_loop(self):
        customer_names(self.session)


class LoopInTearDown(unittest.TestCase):
    def setUp(self):
        self.session = make_sync_session()

    def tearDown(self):
        customer_names(self.session)

    def test_one_query(self):
        self.session.get(Customer, 1)


class LoopInCleanups(unittest.TestCase):
    def setUp(self):
        self.session = make_sync_session()
        self.addCleanup(customer_names, self.session)

    def test_one_query(self):
        self.session.get(Customer, 1)
        # a cleanup the test method adds is tear-down too
        self.addCleanup(customer_names, self.session)
"""


@pytest.fixture
def project(pytester: pytest.Pytester) -> pytest.Pytester:
    pytester.makepyfile(qgmodels=MODELS, shop=SHOP)
    return pytester


def _tests(project: pytest.Pytester) -> dict[str, Any]:
    """Class name -> its test's entry in out.json."""
    tests = json.loads((project.path / "out.json").read_text())["tests"]
    return {key.split("::")[1]: value for key, value in tests.items()}


def test_set_up_tear_down_and_cleanups_are_not_measured(
    project: pytest.Pytester,
) -> None:
    project.makepyfile(test_cases=CASES)
    result = project.runpytest("--queryguard-json=out.json")
    result.assert_outcomes(passed=3, failed=1)
    result.stdout.fnmatch_lines(
        ["*LoopInTheTest.test_loop*", "*Order.customer was lazy-loaded*"]
    )
    tests = _tests(project)
    assert tests["LoopInTheTest"]["findings"] != []
    for name in ("LoopInSetUp", "LoopInTearDown", "LoopInCleanups"):
        # the session.get() alone
        assert tests[name]["findings"] == [], name
        assert tests[name]["statements"] == 1, (name, tests[name])


def test_the_option_measures_them_again(project: pytest.Pytester) -> None:
    project.makepyfile(test_cases=CASES)
    result = project.runpytest(
        "-o", "queryguard_measure_unittest_setup=true", "--queryguard-json=out.json"
    )
    result.assert_outcomes(failed=4)
    for name, entry in _tests(project).items():
        assert [f["label"] for f in entry["findings"]] == ["Order.customer"], name


def test_the_option_must_be_a_bool(project: pytest.Pytester) -> None:
    project.makepyfile(test_cases=CASES)
    result = project.runpytest("-o", "queryguard_measure_unittest_setup=maybe")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*queryguard_measure_unittest_setup*"])


def test_a_budget_counts_the_test_method_only(project: pytest.Pytester) -> None:
    project.makepyfile(
        test_cases="""
        import unittest

        import pytest
        from qgmodels import Customer, make_sync_session


        class Budgeted(unittest.TestCase):
            def setUp(self):
                self.session = make_sync_session()

            @pytest.mark.max_queries(1)
            def test_one_query(self):
                self.session.get(Customer, 1)
        """
    )
    project.runpytest().assert_outcomes(passed=1)
    # with the old behaviour make_sync_session()'s statements count too
    result = project.runpytest("-o", "queryguard_measure_unittest_setup=true")
    result.assert_outcomes(failed=1)
    # the set-up statements differ per database: SQLite 9, MySQL 7
    result.stdout.re_match_lines([r".*expected at most 1 query, got (?!1\b)\d+"])


def test_a_failing_or_skipping_set_up_is_unchanged(project: pytest.Pytester) -> None:
    project.makepyfile(
        test_cases="""
        import unittest

        from qgmodels import make_sync_session
        from shop import customer_names


        class Broken(unittest.TestCase):
            def setUp(self):
                customer_names(make_sync_session())
                raise RuntimeError("set-up broke")

            def test_never_runs(self):
                raise AssertionError("not reached")


        class Skipping(unittest.TestCase):
            def setUp(self):
                customer_names(make_sync_session())
                self.skipTest("not today")

            def test_never_runs(self):
                raise AssertionError("not reached")


        class After(unittest.TestCase):
            def test_loop(self):
                customer_names(make_sync_session())
        """
    )
    result = project.runpytest("-rs")
    result.assert_outcomes(failed=2, skipped=1)
    out = result.stdout.str()
    assert "RuntimeError: set-up broke" in out
    # the wrapper around setUp() is no frame of the failure
    assert "pytest_queryguard/unittest_setup.py" not in out
    assert "not reached" not in out
    result.stdout.fnmatch_lines(["*not today*"])
    # the next test is measured as ever, and only it reports the N+1
    assert out.count("N+1 detected") == 1, out
    result.stdout.fnmatch_lines(["*After.test_loop*", "*N+1 detected*"])


def test_sub_tests_are_still_measured(project: pytest.Pytester) -> None:
    project.makepyfile(
        test_cases="""
        import unittest

        from qgmodels import make_sync_session
        from shop import customer_names


        class Parts(unittest.TestCase):
            def setUp(self):
                self.session = make_sync_session()

            def test_parts(self):
                for i in range(2):
                    with self.subTest(i=i):
                        customer_names(self.session)
        """
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*Order.customer was lazy-loaded*"])


def test_async_set_up_and_tear_down_are_not_measured(
    project: pytest.Pytester,
) -> None:
    project.makepyfile(
        test_cases="""
        import unittest

        from qgmodels import make_sync_session
        from shop import customer_names


        class Quiet(unittest.IsolatedAsyncioTestCase):
            async def asyncSetUp(self):
                self.session = make_sync_session()
                customer_names(self.session)

            async def asyncTearDown(self):
                customer_names(self.session)

            async def test_nothing(self):
                pass


        class Loud(unittest.IsolatedAsyncioTestCase):
            async def asyncSetUp(self):
                self.session = make_sync_session()

            async def test_loop(self):
                customer_names(self.session)
        """
    )
    result = project.runpytest("-p", "no:asyncio")
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(["*Loud::test_loop*"])


def test_pdb_defers_tear_down_outside_the_measurement(
    project: pytest.Pytester,
) -> None:
    project.makepyfile(test_cases=CASES)
    # --pdb runs tearDown() in the teardown phase; no test fails into pdb here
    result = project.runpytest("--pdb", "-k", "not LoopInTheTest")
    result.assert_outcomes(passed=3, deselected=1)
    assert "internal error" not in result.stdout.str()


def test_record_queries_in_set_up_still_records(project: pytest.Pytester) -> None:
    project.makepyfile(
        test_cases="""
        import unittest

        from pytest_queryguard import NPlusOneDetected, record_queries
        from qgmodels import make_sync_session
        from shop import customer_names


        class Recorded(unittest.TestCase):
            def setUp(self):
                self.session = make_sync_session()
                with record_queries() as log:
                    customer_names(self.session)
                self.log = log

            def test_the_log(self):
                assert self.log.count == 4
                with self.assertRaises(NPlusOneDetected):
                    self.log.assert_no_nplusone()
        """
    )
    project.runpytest().assert_outcomes(passed=1)


def test_reads_in_tear_down_still_count_for_the_unused_checks(
    project: pytest.Pytester,
) -> None:
    project.makepyfile(
        test_cases="""
        import unittest

        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        from qgmodels import Customer, make_sync_session


        class EagerInSetUp(unittest.TestCase):
            def setUp(self):
                # loaded and never read, but in set-up: not judged
                self.session = make_sync_session()
                stmt = select(Customer).options(selectinload(Customer.orders))
                assert [c.name for c in self.session.scalars(stmt).all()]

            def test_nothing(self):
                pass


        class ReadInTearDown(unittest.TestCase):
            def setUp(self):
                self.session = make_sync_session()

            def tearDown(self):
                assert [len(c.orders) for c in self.customers] == [2, 2, 2]

            def test_eager_load(self):
                stmt = select(Customer).options(selectinload(Customer.orders))
                self.customers = self.session.scalars(stmt).all()


        class NeverRead(unittest.TestCase):
            def test_eager_load(self):
                session = make_sync_session()
                stmt = select(Customer).options(selectinload(Customer.orders))
                assert [c.name for c in session.scalars(stmt).all()]
        """
    )
    result = project.runpytest("-o", "queryguard_unused_eager_load=fail")
    result.assert_outcomes(passed=2, failed=1)
    result.stdout.fnmatch_lines(["*NeverRead.test_eager_load*", "*Customer.orders*"])


@pytest.mark.parametrize("mode", ["fail", "off"])
def test_the_queryguard_fixture_leaves_set_up_out(
    project: pytest.Pytester, mode: str
) -> None:
    project.makepyfile(
        test_cases="""
        import unittest

        import pytest
        from qgmodels import Customer, make_sync_session


        class Counted(unittest.TestCase):
            @pytest.fixture(autouse=True)
            def _guard(self, queryguard):
                self.guard = queryguard

            def setUp(self):
                self.session = make_sync_session()

            def test_count(self):
                self.session.get(Customer, 1)
                assert self.guard.count == 1
        """
    )
    project.runpytest("--queryguard-mode", mode).assert_outcomes(passed=1)


def test_a_wrapped_call_in_the_test_method_keeps_the_parents_origin(
    project: pytest.Pytester,
) -> None:
    project.makepyfile(
        test_cases="""
        import unittest

        from qgmodels import Order, make_sync_session


        class Midway(unittest.TestCase):
            def setUp(self):
                self.session = make_sync_session()

            def test_loop(self):
                orders = self.session.query(Order).all()
                self.doCleanups()  # paused, then measured again
                assert [order.customer.name for order in orders]
        """
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(
        [
            "*Order.customer was lazy-loaded 3 times*",
            "*parents loaded at test_cases.py:11 in test_loop*",
        ]
    )


# --- SetUpPause on its own ----------------------------------------------------


def _phases(case: type[unittest.TestCase], name: str) -> dict[str, bool]:
    """Run ``case(name)`` under a pushed collector, with its set-up and
    tear-down paused: phase -> whether the collector was active in it."""
    seen: dict[str, bool] = {}
    collector = QueryCollector()
    test = case(name)
    test.seen = seen  # type: ignore[attr-defined]
    test.collector = collector  # type: ignore[attr-defined]
    collectors.push(collector)
    pause = SetUpPause(collector)
    try:
        pause.install(test)
        result = unittest.TestResult()
        test.run(result)
        assert result.wasSuccessful(), result.errors + result.failures
        assert any(c is collector for c in collectors.active())
    finally:
        pause.end()
        collectors.pop(collector)
    # the instance has its own methods back
    assert not set(vars(test)) & {"setUp", "tearDown", "doCleanups"}
    return seen


def _active(test: Any, phase: str) -> None:
    test.seen[phase] = any(c is test.collector for c in collectors.active())


class _Sync(unittest.TestCase):
    __test__ = False  # run by _phases(), not collected

    def setUp(self) -> None:
        _active(self, "setUp")
        self.addCleanup(_active, self, "cleanup of setUp")

    def tearDown(self) -> None:
        _active(self, "tearDown")
        self.doCleanups()  # nested in the paused tearDown

    def test_body(self) -> None:
        _active(self, "test")
        self.addCleanup(_active, self, "cleanup of the test")
        with self.subTest(part=1):
            _active(self, "subTest")


class _Async(unittest.IsolatedAsyncioTestCase):
    __test__ = False

    async def asyncSetUp(self) -> None:
        _active(self, "asyncSetUp")
        await asyncio.sleep(0)
        _active(self, "asyncSetUp after await")

    async def asyncTearDown(self) -> None:
        _active(self, "asyncTearDown")

    async def test_body(self) -> None:
        _active(self, "test")
        self.addAsyncCleanup(self._cleanup)

    async def _cleanup(self) -> None:
        _active(self, "async cleanup")


def test_only_the_test_method_runs_measured() -> None:
    assert _phases(_Sync, "test_body") == {
        "setUp": False,
        "test": True,
        "subTest": True,
        "tearDown": False,
        "cleanup of the test": False,
        "cleanup of setUp": False,
    }


def test_only_the_async_test_method_runs_measured() -> None:
    assert _phases(_Async, "test_body") == {
        "asyncSetUp": False,
        "asyncSetUp after await": False,
        "test": True,
        "asyncTearDown": False,
        "async cleanup": False,
    }


def test_nothing_resumes_after_the_measurement_ended() -> None:
    collector = QueryCollector()
    collectors.push(collector)
    pause = SetUpPause(collector)
    assert pause.pause()
    assert not pause.pause()  # nested: the outer one resumes
    pause.end()
    pause.resume()
    assert collector not in collectors.active()


class _Broken(unittest.TestCase):
    __test__ = False

    def setUp(self) -> None:
        raise RuntimeError("set-up broke")

    def test_body(self) -> None:
        raise AssertionError("not reached")


def test_a_set_up_error_is_reported_without_the_wrapper() -> None:
    collector = QueryCollector()
    test = _Broken("test_body")
    collectors.push(collector)
    pause = SetUpPause(collector)
    try:
        pause.install(test)
        result = unittest.TestResult()
        test.run(result)
        assert any(c is collector for c in collectors.active())
    finally:
        pause.end()
        collectors.pop(collector)
    [(_, report)] = result.errors
    assert "RuntimeError: set-up broke" in report
    assert "not reached" not in report
    assert "pytest_queryguard" not in report, report
