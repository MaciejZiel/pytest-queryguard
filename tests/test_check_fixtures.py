"""N+1 findings in the setup of the project's fixtures (queryguard_fixtures).

These sessions run with the default ``queryguard_test_code = off``, as a
project's do: rows a fixture seeds itself are test code.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from .conftest import INNER_ADDOPTS

# pytester runs sessions in-process, so the outer plugin sees their queries too.
pytestmark = pytest.mark.allow_nplusone

MODELS = (Path(__file__).parent / "models.py").read_text()

APP = """
from sqlalchemy import select
from qgmodels import Customer, Order


def customer_names(session):
    return [o.customer.name for o in session.query(Order).all()]


def lookup(session, name):
    return session.scalars(select(Customer).where(Customer.name == name)).first()
"""

HEADER = "queryguard: N+1 detected in the setup of fixture"


@pytest.fixture
def project(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("PYTEST_ADDOPTS", INNER_ADDOPTS)
    pytester.makepyfile(qgmodels=MODELS, shop=APP)
    pytester.makeini("[pytest]\nqueryguard_fixtures = fail\n")
    return pytester


def report_fixture(decorator: str = "@pytest.fixture") -> str:
    return f"""
import pytest
from qgmodels import make_sync_session
from shop import customer_names


{decorator}
def report():
    return customer_names(make_sync_session())
"""


def test_off_by_default(project: Any) -> None:
    project.makeini("[pytest]\n")
    project.makepyfile(report_fixture() + "\ndef test_a(report):\n    assert report\n")
    result = project.runpytest()
    result.assert_outcomes(passed=1)


def test_fail_names_the_fixture_and_the_line(project: Any) -> None:
    project.makepyfile(report_fixture() + "\ndef test_a(report):\n    assert report\n")
    result = project.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(
        [
            f"{HEADER} 'report'",
            "*Order.customer was lazy-loaded*",
            "*first at shop.py:*in customer_names",
        ]
    )


def test_warn(project: Any) -> None:
    project.makepyfile(report_fixture() + "\ndef test_a(report):\n    assert report\n")
    result = project.runpytest("-o", "queryguard_fixtures=warn")
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines([f"*QueryGuardWarning: {HEADER} 'report'"])


def test_warn_mode_only_warns(project: Any) -> None:
    project.makepyfile(report_fixture() + "\ndef test_a(report):\n    assert report\n")
    result = project.runpytest("--queryguard-mode=warn")
    result.assert_outcomes(passed=1, warnings=1)


def test_mode_off_checks_nothing(project: Any) -> None:
    project.makepyfile(report_fixture() + "\ndef test_a(report):\n    assert report\n")
    result = project.runpytest("--queryguard-mode=off")
    result.assert_outcomes(passed=1)
    result.stdout.no_fnmatch_line("*N+1 detected*")


def test_an_invalid_value_is_a_usage_error(project: Any) -> None:
    project.makepyfile("def test_a():\n    pass\n")
    result = project.runpytest("-o", "queryguard_fixtures=maybe")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*queryguard_fixtures*"])


def test_rows_a_fixture_seeds_are_not_reported(project: Any) -> None:
    """Test code of the fixture, and one application call per fixture."""
    project.makeconftest(
        """
        import pytest
        from qgmodels import Customer, Order, make_sync_session
        from shop import lookup


        @pytest.fixture
        def session():
            return make_sync_session()


        @pytest.fixture
        def seeded(session):
            for i in range(10, 20):
                customer = Customer(id=i, name=f"c{i}")
                session.add(customer)
                session.flush()
                session.refresh(customer)
            for i in range(10, 20):
                assert lookup(session, f"c{i}")
            for order in session.query(Order).all():
                assert order.customer.name
            return session
        """
    )
    project.makepyfile("def test_a(seeded):\n    assert seeded\n")
    result = project.runpytest()
    result.assert_outcomes(passed=1)


def test_each_fixture_is_measured_on_its_own(project: Any) -> None:
    """Six fixtures with one lookup each are no loop."""
    fixtures = "\n".join(
        f"""
@pytest.fixture
def c{i}(session):
    return lookup(session, "customer {i}")
"""
        for i in range(6)
    )
    project.makepyfile(
        "import pytest\nfrom qgmodels import make_sync_session\n"
        "from shop import lookup\n\n\n@pytest.fixture\ndef session():\n"
        "    return make_sync_session()\n"
        + fixtures
        + "\ndef test_a(c0, c1, c2, c3, c4, c5):\n    pass\n"
    )
    project.runpytest().assert_outcomes(passed=1)


def test_a_wide_fixture_fails_only_the_first_test(project: Any) -> None:
    project.makepyfile(
        report_fixture('@pytest.fixture(scope="module")')
        + "\ndef test_a(report):\n    pass\n\n\ndef test_b(report):\n    pass\n"
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1, passed=1)
    result.stdout.fnmatch_lines(["FAILED *::test_a - *"])


@pytest.mark.parametrize(
    "first",
    [
        "def test_a(report):\n    assert False\n",
        "def test_a(report):\n    pytest.skip('x')\n",
        "@pytest.mark.allow_nplusone\ndef test_a(report):\n    pass\n",
    ],
    ids=["fails", "skips", "exempt"],
)
def test_a_wide_fixture_waits_for_a_test_that_can_report(
    project: Any, first: str
) -> None:
    project.makepyfile(
        report_fixture('@pytest.fixture(scope="session")')
        + "\n"
        + first
        + "\n\ndef test_b(report):\n    pass\n"
    )
    result = project.runpytest()
    result.stdout.fnmatch_lines([f"*{HEADER} 'report'*", "FAILED *::test_b - *"])


def test_a_function_fixture_of_a_failed_test_is_dropped(project: Any) -> None:
    project.makepyfile(
        report_fixture()
        + "\ndef test_a(report):\n    assert False\n\n\ndef test_b():\n    pass\n"
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1, passed=1)
    result.stdout.no_fnmatch_line(f"*{HEADER}*")


def test_a_fixture_requested_in_the_test_body_is_reported_once(project: Any) -> None:
    project.makepyfile(
        report_fixture()
        + "\ndef test_a(request):\n    request.getfixturevalue('report')\n"
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1)
    assert result.stdout.str().count("Order.customer was lazy-loaded") == 1
    result.stdout.no_fnmatch_line(f"*{HEADER}*")


def test_a_fixture_requested_by_a_fixture_is_reported_once(project: Any) -> None:
    project.makepyfile(
        report_fixture()
        + "\n@pytest.fixture\ndef outer(request):\n"
        + "    return request.getfixturevalue('report')\n"
        + "\ndef test_a(outer):\n    pass\n"
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1)
    assert result.stdout.str().count("Order.customer was lazy-loaded") == 1


def test_a_yield_fixture_and_its_teardown(project: Any) -> None:
    """The setup is checked up to the yield, the teardown is not."""
    project.makepyfile(
        """
        import pytest
        from qgmodels import make_sync_session
        from shop import customer_names


        @pytest.fixture
        def before():
            customer_names(make_sync_session())
            yield


        @pytest.fixture
        def after():
            yield
            customer_names(make_sync_session())


        def test_before(before):
            pass


        def test_after(after):
            pass
        """
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1, passed=1)
    result.stdout.fnmatch_lines([f"{HEADER} 'before'"])


def test_a_fixture_that_raises(project: Any) -> None:
    project.makepyfile(
        report_fixture().replace("return customer_names", "assert not customer_names")
        + "\ndef test_a(report):\n    pass\n\n\ndef test_b():\n    pass\n"
    )
    result = project.runpytest()
    result.assert_outcomes(errors=1, passed=1)
    result.stdout.no_fnmatch_line("*N+1 detected*")


def test_the_body_and_a_fixture_both_report(project: Any) -> None:
    project.makepyfile(
        report_fixture()
        + "\ndef test_a(report):\n    customer_names(make_sync_session())\n"
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["queryguard: N+1 detected", f"{HEADER} 'report'"])


def test_the_budget_of_the_test_does_not_count_fixtures(project: Any) -> None:
    project.makepyfile(
        report_fixture()
        + "\n@pytest.mark.max_queries(0)\ndef test_a(report):\n    pass\n"
    )
    result = project.runpytest("-o", "queryguard_fixtures=warn")
    result.assert_outcomes(passed=1, warnings=1)


def test_a_marker_pattern_that_matches_only_the_fixture_is_not_stale(
    project: Any,
) -> None:
    project.makepyfile(
        report_fixture()
        + "\n@pytest.mark.allow_nplusone('Order.customer')\n"
        + "def test_a(report):\n    pass\n"
        + "\n\n@pytest.mark.allow_nplusone('Order.customer')\n"
        + "def test_b():\n    customer_names(make_sync_session())\n"
        + "\n\n@pytest.mark.allow_nplusone('Order.other')\n"
        + "def test_c():\n    pass\n"
    )
    result = project.runpytest()
    result.assert_outcomes(passed=3)
    text = result.stdout.str()
    assert "Order.other" in text
    assert "::test_a" not in text


def test_an_ignore_block_in_the_fixture(project: Any) -> None:
    project.makepyfile(
        report_fixture()
        .replace(
            "import pytest\n", "import pytest\nfrom pytest_queryguard import ignore\n"
        )
        .replace(
            "    return customer_names(make_sync_session())",
            "    with ignore('relationship-load'):\n"
            "        return customer_names(make_sync_session())",
        )
        + "\ndef test_a(report):\n    pass\n"
    )
    result = project.runpytest()
    result.assert_outcomes(passed=1)
    result.stdout.no_fnmatch_line("*ignore('relationship-load')*")


def test_baseline_holds_a_fixture_finding(project: Any) -> None:
    project.makepyfile(report_fixture() + "\ndef test_a(report):\n    pass\n")
    base = "--queryguard-baseline=qg.json"
    project.runpytest(base, "--queryguard-update-baseline").assert_outcomes(passed=1)
    assert "Order.customer" in (project.path / "qg.json").read_text()
    result = project.runpytest(base)
    result.assert_outcomes(passed=1)
    result.stdout.no_fnmatch_line("*stale*")


def test_the_json_report_has_it(project: Any) -> None:
    project.makepyfile(report_fixture() + "\ndef test_a(report):\n    pass\n")
    project.runpytest("--queryguard-json=out.json").assert_outcomes(failed=1)
    tests = json.loads((project.path / "out.json").read_text())["tests"]
    ((_, entry),) = tests.items()
    assert [f["label"] for f in entry["findings"]] == ["Order.customer"]
    assert entry["statements"] == 0


def test_under_xdist(project: Any) -> None:
    pytest.importorskip("xdist")
    project.makepyfile(report_fixture() + "\ndef test_a(report):\n    pass\n")
    result = project.runpytest_subprocess("-p", "xdist", "-n", "1")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines([f"*{HEADER} 'report'"])


def test_the_fixtures_of_an_installed_plugin_are_not_checked(project: Any) -> None:
    site = project.mkdir("site-packages")
    (site / "someplugin.py").write_text(report_fixture())
    project.syspathinsert(site)
    project.syspathinsert(project.path)
    project.makepyfile("def test_a(report):\n    pass\n")
    project.runpytest("-p", "someplugin").assert_outcomes(passed=1)


def test_a_loop_in_the_test_over_a_fixtures_rows_is_unchanged(project: Any) -> None:
    """Rows loaded in a checked fixture are still loaded before the test."""
    project.makepyfile(
        """
        import pytest
        from qgmodels import Order, make_sync_session


        @pytest.fixture
        def orders():
            session = make_sync_session()
            return session, session.query(Order).all()


        def test_a(orders):
            assert [o.customer.name for o in orders[1]]
        """
    )
    texts = []
    for value in ("off", "fail"):
        result = project.runpytest(
            "-o", "queryguard_test_code=fail", "-o", f"queryguard_fixtures={value}"
        )
        result.assert_outcomes(failed=1)
        texts.append(
            [
                line
                for line in result.stdout.lines
                if "=====" not in line and "seconds" not in line
            ]
        )
    assert texts[0] == texts[1]


def test_an_async_fixture(project: Any) -> None:
    pytest.importorskip("anyio")
    project.makepyfile(
        """
        import pytest
        from qgmodels import make_sync_session
        from shop import customer_names


        @pytest.fixture
        def anyio_backend():
            return "asyncio"


        @pytest.fixture
        async def report(anyio_backend):
            yield customer_names(make_sync_session())


        @pytest.mark.anyio
        async def test_a(report):
            assert report
        """
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines([f"{HEADER} 'report'"])


def test_statements_of_a_fixtures_thread_pool(project: Any) -> None:
    project.makepyfile(
        """
        import pytest
        from concurrent.futures import ThreadPoolExecutor
        from qgmodels import make_sync_session
        from shop import customer_names


        @pytest.fixture
        def report():
            with ThreadPoolExecutor(1) as pool:
                return pool.submit(customer_names, make_sync_session()).result()


        def test_a(report):
            pass
        """
    )
    project.runpytest().assert_outcomes(failed=1)


def test_a_test_that_does_not_use_the_fixture_never_reports_it(project: Any) -> None:
    project.makepyfile(
        test_a=report_fixture('@pytest.fixture(scope="session")')
        + "\n@pytest.mark.allow_nplusone\ndef test_a(report):\n    pass\n",
        test_b="def test_b():\n    pass\n",
    )
    project.runpytest().assert_outcomes(passed=2)


def test_a_test_stopped_by_strict_mode_leaves_it_for_the_next(project: Any) -> None:
    project.makepyfile(
        report_fixture('@pytest.fixture(scope="module")')
        + "\ndef test_a(report):\n    customer_names(make_sync_session())\n"
        + "\n\ndef test_b(report):\n    pass\n"
    )
    result = project.runpytest("-o", "queryguard_strict=true")
    result.assert_outcomes(failed=2)
    assert result.stdout.str().count(f"{HEADER} 'report'\n") == 1


def test_a_rerun_of_the_test_reports_a_wide_fixture_again(project: Any) -> None:
    project.makeconftest(
        """
        from _pytest.runner import runtestprotocol


        def pytest_runtest_protocol(item, nextitem):
            for _ in range(2 if nextitem else 1):  # as pytest-rerunfailures
                item._initrequest()
                reports = runtestprotocol(item, nextitem=nextitem, log=False)
            for report in reports:
                item.ihook.pytest_runtest_logreport(report=report)
            return True
        """
    )
    project.makepyfile(
        report_fixture('@pytest.fixture(scope="session")')
        + "\ndef test_a(report):\n    pass\n\n\ndef test_b(report):\n    pass\n"
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1, passed=1)
    result.stdout.fnmatch_lines([f"{HEADER} 'report'"])


def test_a_wide_fixture_requested_by_name_in_a_fixture(project: Any) -> None:
    """Reported under its own name, also when the first test cannot."""
    project.makepyfile(
        report_fixture('@pytest.fixture(scope="session")')
        + "\n@pytest.fixture\ndef outer(request):\n"
        + "    return request.getfixturevalue('report')\n"
        + "\ndef test_a(outer):\n    assert False\n"
        + "\n\ndef test_b(outer):\n    pass\n"
    )
    result = project.runpytest()
    result.assert_outcomes(failed=2)
    result.stdout.fnmatch_lines([f"{HEADER} 'report'"])
    result.stdout.no_fnmatch_line(f"*{HEADER} 'outer'*")


def test_an_exempt_test_keeps_the_baseline_entry_of_its_fixture(project: Any) -> None:
    source = (
        report_fixture('@pytest.fixture(scope="module")')
        + "\ndef test_a(report):\n    pass\n"
    )
    project.makepyfile(test_a=source)
    base = "--queryguard-baseline=qg.json"
    project.runpytest(base, "--queryguard-update-baseline").assert_outcomes(passed=1)
    project.makepyfile(
        test_a=source.replace("def test_a", "@pytest.mark.allow_nplusone\ndef test_a")
    )
    project.runpytest(base, "--queryguard-prune-baseline").assert_outcomes(passed=1)
    assert "Order.customer" in (project.path / "qg.json").read_text()


def test_the_loop_of_a_fixture_in_a_plugin_module_is_test_code(project: Any) -> None:
    project.makeconftest('pytest_plugins = ["shopfixtures"]')
    project.makepyfile(
        shopfixtures="""
        import pytest
        from qgmodels import Order, make_sync_session


        @pytest.fixture
        def seeded():
            session = make_sync_session()
            assert [o.customer.name for o in session.query(Order).all()]
            return session
        """,
        test_a="def test_a(seeded):\n    pass\n",
    )
    project.syspathinsert(project.path)
    project.runpytest().assert_outcomes(passed=1)


def test_the_projects_own_installed_package_is_checked(project: Any) -> None:
    """The project installed non-editable, as tox does."""
    (project.mkdir("src") / "myproj.py").write_text("")
    site = project.mkdir("site-packages")
    (site / "myproj.py").write_text(report_fixture())
    project.syspathinsert(site)
    project.syspathinsert(project.path)
    project.makepyfile("def test_a(report):\n    pass\n")
    project.runpytest("-p", "myproj").assert_outcomes(failed=1)


SETUP_IMPORTS = """
import unittest

import pytest
from qgmodels import make_sync_session
from shop import customer_names, lookup
"""

SETUP_METHODS = {
    "setUp()": """
class TestReport(unittest.TestCase):
    def setUp(self):
        self.names = customer_names(make_sync_session())

    def test_a(self):
        assert self.names
""",
    "asyncSetUp()": """
class TestReport(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.names = customer_names(make_sync_session())

    async def test_a(self):
        assert self.names
""",
    "setUpClass()": """
class TestReport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.names = customer_names(make_sync_session())

    def test_a(self):
        assert self.names
""",
    "setup_method()": """
class TestReport:
    def setup_method(self):
        self.names = customer_names(make_sync_session())

    def test_a(self):
        assert self.names
""",
    "setup_class()": """
class TestReport:
    @classmethod
    def setup_class(cls):
        cls.names = customer_names(make_sync_session())

    def test_a(self):
        assert self.names
""",
    "setup_module()": """
def setup_module():
    customer_names(make_sync_session())


def test_a():
    pass
""",
    "setup_function()": """
def setup_function():
    customer_names(make_sync_session())


def test_a():
    pass
""",
}


@pytest.mark.parametrize("name", SETUP_METHODS)
def test_a_set_up_method_is_checked_as_a_fixture(project: Any, name: str) -> None:
    project.makepyfile(SETUP_IMPORTS + SETUP_METHODS[name])
    result = project.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(
        [
            f"queryguard: N+1 detected in {name}",
            "*Order.customer was lazy-loaded*",
            "*first at shop.py:*in customer_names",
        ]
    )
    project.runpytest("-o", "queryguard_fixtures=off").assert_outcomes(passed=1)
    warned = project.runpytest("-o", "queryguard_fixtures=warn")
    warned.assert_outcomes(passed=1, warnings=1)


def test_the_rows_a_set_up_method_seeds_are_not_reported(project: Any) -> None:
    """Also those of a base class in a plain module, as a fixture's module."""
    project.makepyfile(
        base="""
        import unittest

        from qgmodels import make_sync_session
        from shop import lookup


        class Unit(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                super().setUpClass()
                for name in "abcdef":
                    lookup(make_sync_session(), name)

            def setUp(self):
                super().setUp()
                for name in "abcdef":
                    lookup(make_sync_session(), name)


        class Plain:
            def setup_method(self):
                for name in "abcdef":
                    lookup(make_sync_session(), name)
        """,
        test_it="""
        import base


        class TestUnit(base.Unit):
            def test_a(self):
                pass


        class TestPlain(base.Plain):
            def test_b(self):
                pass
        """,
    )
    project.runpytest().assert_outcomes(passed=2)


def test_set_up_reports_at_each_test_and_set_up_class_at_the_first(
    project: Any,
) -> None:
    project.makepyfile(
        SETUP_IMPORTS
        + SETUP_METHODS["setUp()"]
        + "\n    def test_b(self):\n        pass\n"
        + SETUP_METHODS["setUpClass()"].replace("TestReport", "TestOther")
        + "\n    def test_b(self):\n        pass\n"
    )
    result = project.runpytest()
    result.assert_outcomes(failed=3, passed=1)


def test_set_up_and_the_test_method_are_two_reports(project: Any) -> None:
    """The method's finding is its own; one call in each is no loop."""
    project.makepyfile(
        SETUP_IMPORTS
        + """
class TestReport(unittest.TestCase):
    def setUp(self):
        self.session = make_sync_session()
        customer_names(self.session)

    def test_a(self):
        customer_names(make_sync_session())

    def tearDown(self):
        customer_names(make_sync_session())
"""
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1)
    text = result.stdout.str()
    assert text.count("queryguard: N+1 detected in setUp()\n") == 1
    assert text.count("queryguard: N+1 detected\n") == 1


def test_set_up_that_raises_or_skips_keeps_its_outcome(project: Any) -> None:
    project.makepyfile(
        SETUP_IMPORTS
        + """
class TestRaises(unittest.TestCase):
    def setUp(self):
        customer_names(make_sync_session())
        raise RuntimeError("broken set-up")

    def test_a(self):
        pass


class TestSkips(unittest.TestCase):
    def setUp(self):
        customer_names(make_sync_session())
        self.skipTest("not here")

    def test_a(self):
        pass


class TestAfter(unittest.TestCase):
    def test_a(self):
        pass
"""
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1, skipped=1, passed=1)
    result.stdout.fnmatch_lines(["*RuntimeError: broken set-up*"])
    result.stdout.no_fnmatch_line("*N+1 detected*")


def test_set_up_measured_with_the_test_is_reported_once(project: Any) -> None:
    project.makepyfile(SETUP_IMPORTS + SETUP_METHODS["setUp()"])
    result = project.runpytest("-o", "queryguard_measure_unittest_setup=true")
    result.assert_outcomes(failed=1)
    assert result.stdout.str().count("queryguard: N+1 detected\n") == 1
    result.stdout.no_fnmatch_line("*detected in setUp()*")


def test_the_budget_of_a_unittest_test_leaves_set_up_out(project: Any) -> None:
    project.makepyfile(
        SETUP_IMPORTS
        + SETUP_METHODS["setUp()"].replace(
            "    def test_a", "    @pytest.mark.max_queries(0)\n    def test_a"
        )
    )
    result = project.runpytest("-o", "queryguard_fixtures=warn")
    result.assert_outcomes(passed=1, warnings=1)


@pytest.mark.parametrize("ending", ["self.fail('no')", "self.skipTest('no')"])
def test_set_up_class_waits_for_a_test_that_can_report(
    project: Any, ending: str
) -> None:
    """unittest keeps the outcome of a test aside, not raised."""
    project.makepyfile(
        SETUP_IMPORTS
        + SETUP_METHODS["setUpClass()"].replace("assert self.names", ending)
        + "\n    def test_b(self):\n        pass\n"
    )
    result = project.runpytest("-rA")
    result.stdout.fnmatch_lines(["queryguard: N+1 detected in setUpClass()"])
    result.stdout.fnmatch_lines(["FAILED *::test_b*"])


def test_set_up_that_skips_or_raises_warns_nothing(project: Any) -> None:
    project.makepyfile(
        SETUP_IMPORTS
        + """
class TestSkips(unittest.TestCase):
    def setUp(self):
        customer_names(make_sync_session())
        self.skipTest("not here")

    def test_a(self):
        pass


class TestRaises(unittest.TestCase):
    def setUp(self):
        customer_names(make_sync_session())
        raise RuntimeError("broken set-up")

    def test_a(self):
        pass
"""
    )
    result = project.runpytest(
        "-o", "queryguard_fixtures=warn", "--queryguard-json=out.json"
    )
    result.assert_outcomes(skipped=1, failed=1, warnings=0)
    tests = json.loads((project.path / "out.json").read_text())["tests"]
    assert not any(test["findings"] for test in tests.values())


def test_the_set_up_of_an_installed_base_class_is_not_checked(project: Any) -> None:
    """As the fixtures of an installed plugin; one the project adds to is."""
    package = project.path / "lib" / "site-packages" / "unitkit"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        """
import unittest

from qgmodels import make_sync_session
from shop import customer_names


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        customer_names(make_sync_session())

    def setUp(self):
        customer_names(make_sync_session())


class Plain:
    def setup_method(self):
        customer_names(make_sync_session())
"""
    )
    project.syspathinsert(package.parent)
    project.makepyfile(
        """
        import unitkit


        class TestCase(unitkit.Case):
            def test_a(self):
                pass


        class TestPlain(unitkit.Plain):
            def test_b(self):
                pass


        class TestOwn(unitkit.Case):
            def setUp(self):
                super().setUp()

            def test_c(self):
                pass
        """
    )
    result = project.runpytest()
    result.assert_outcomes(passed=2, failed=1)
    result.stdout.fnmatch_lines(["queryguard: N+1 detected in setUp()"])


@pytest.mark.parametrize("name", ["setUp", "asyncSetUp"])
def test_a_loop_in_the_test_over_rows_of_set_up_is_unchanged(
    project: Any, name: str
) -> None:
    """The rows that a checked setUp() loaded are loaded before the test."""
    case, word = (
        ("IsolatedAsyncioTestCase", "async ")
        if "async" in name
        else (
            "TestCase",
            "",
        )
    )
    project.makepyfile(
        app="""
        def names(orders):
            return [order.customer.name for order in orders]


        def one(order):
            return order.customer.name
        """,
        test_it=f"""
        import unittest

        from app import names, one
        from qgmodels import Order, make_sync_session


        class TestLoop(unittest.{case}):
            {word}def {name}(self):
                self.session = make_sync_session()  # an instance holds it weakly
                query = self.session.query(Order).order_by(Order.id)
                self.a = query.filter_by(id=10).one()
                self.b = query.filter_by(id=20).one()
                self.c = query.filter_by(id=30).one()
                self.other = make_sync_session()
                self.rows = self.other.query(Order).all()

            {word}def test_loop(self):
                assert names([self.a, self.b, self.c])

            {word}def test_lines(self):
                assert one(self.rows[0])
                assert one(self.rows[2])
                assert one(self.rows[4])
        """,
    )
    texts = []
    for value in ("off", "warn", "fail"):
        # no captured output: asyncio logs a slow step on a busy machine
        result = project.runpytest(
            "-o", f"queryguard_fixtures={value}", "-rpf", "--show-capture=no"
        )
        texts.append(
            [
                line
                for line in result.stdout.lines
                if not line.startswith("==") or "test" in line
            ]
        )
    assert texts[0] == texts[1] == texts[2]
    assert any("N+1 detected" in line for line in texts[0])
