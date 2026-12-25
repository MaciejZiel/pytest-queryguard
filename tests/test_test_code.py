"""Findings of the test code (queryguard_test_code) and calls on separate lines.

These sessions run with the default ``queryguard_test_code = off``: the
autouse fixture of tests/conftest.py gives the other inner sessions ``fail``.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pytest_queryguard import callsite
from pytest_queryguard.messages import format_test_code_summary

from .conftest import INNER_ADDOPTS

# pytester runs sessions in-process, so the outer plugin sees their queries too.
pytestmark = pytest.mark.allow_nplusone

MODELS = (Path(__file__).parent / "models.py").read_text()

# The application: a loop, a lookup, a handler with a lazy load.
APP = """
from sqlalchemy import select
from qgmodels import Customer, Order


def customer_names(session):
    return [o.customer.name for o in session.query(Order).all()]


def lookup(session, name):
    return session.scalars(select(Customer).where(Customer.name == name)).first()


def lookups(session, names):
    return [lookup(session, name) for name in names]


def order_page(session, order_id):
    lookup(session, "c0")
    return session.get(Order, order_id).customer.name


def lookup_twice(session, first, second):
    lookup(session, first)
    return lookup(session, second)


def _customer_name(order):
    return order.customer.name


def _customer_label(order):
    return "customer: " + order.customer.name


HANDLERS = [_customer_name, _customer_label]


def describe(session, order_ids):
    return [HANDLERS[i % 2](session.get(Order, o)) for i, o in enumerate(order_ids)]


def order_counts(session, first_id, second_id):
    first = len(session.get(Customer, first_id).orders)
    second = len(session.get(Customer, second_id).orders)
    return first, second
"""

TEST_LOOP = """
from qgmodels import Order, make_sync_session


def test_loop():
    session = make_sync_session()
    for order in session.query(Order).all():
        _ = order.customer.name
"""

SUMMARY = [
    "*= queryguard: test code =*",
    (
        "1 N+1 finding in test code left out (1 test): the statements ran only in "
        "test modules, conftest.py, factories, helpers under tests/ and the "
        "libraries they called, or once per line in each call that a loop of the "
        "test made into the application."
    ),
    (
        "To see it: pytest -o queryguard_test_code=warn, or set queryguard_test_code "
        "= warn (or fail) in the pytest configuration."
    ),
    "Why: https://maciejziel.github.io/pytest-queryguard/how-detection-works.html#test-code",
]


@pytest.fixture
def project(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("PYTEST_ADDOPTS", INNER_ADDOPTS)
    pytester.makepyfile(qgmodels=MODELS, shop=APP)
    pytester.makeini("[pytest]\n")
    return pytester


def test_a_loop_in_the_test_function_passes_and_is_counted(project: Any) -> None:
    project.makepyfile(test_a=TEST_LOOP)
    result = project.runpytest()
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines([*SUMMARY, "  test_a.py::test_loop"])
    result.stdout.no_fnmatch_line("*N+1 detected*")


def test_warn_reports_it_as_a_warning(project: Any) -> None:
    project.makepyfile(test_a=TEST_LOOP)
    result = project.runpytest("-o", "queryguard_test_code=warn")
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(
        ["*QueryGuardWarning: queryguard: N+1 detected", "*Order.customer was lazy-*"]
    )
    result.stdout.no_fnmatch_line("*in test code left out*")


def test_fail_reports_it_as_before(project: Any) -> None:
    project.makepyfile(test_a=TEST_LOOP)
    result = project.runpytest("-o", "queryguard_test_code=FAIL")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*Order.customer was lazy-loaded*"])


def test_an_invalid_value_is_a_usage_error(project: Any) -> None:
    project.makepyfile(test_a=TEST_LOOP)
    result = project.runpytest("-o", "queryguard_test_code=maybe")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*queryguard_test_code*"])


def test_an_application_loop_called_from_the_test_fails(project: Any) -> None:
    project.makepyfile(
        test_a="""
        from qgmodels import make_sync_session
        from shop import customer_names


        def test_app():
            assert customer_names(make_sync_session())
        """
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(
        ["*Order.customer was lazy-loaded*", "*first at shop.py:*in customer_names"]
    )
    result.stdout.no_fnmatch_line("*in test code left out*")


def test_a_helper_under_tests_is_test_code(project: Any) -> None:
    project.mkdir("tests")
    (project.path / "tests" / "helpers.py").write_text(
        "def names(session):\n"
        "    from qgmodels import Order\n"
        "    return [o.customer.name for o in session.query(Order).all()]\n"
    )
    project.makepyfile(
        test_a="""
        import sys, os
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "tests"))
        from helpers import names
        from qgmodels import make_sync_session


        def test_helper():
            assert names(make_sync_session())
        """
    )
    result = project.runpytest()
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(SUMMARY)


@pytest.mark.parametrize("layout", ["ini in tests", "run in tests"])
def test_a_helper_is_test_code_when_the_rootdir_is_the_tests_folder(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    # tests/ itself is the rootdir: its pytest.ini is the configuration, or
    # with no configuration file pytest runs from inside it
    monkeypatch.setenv("PYTEST_ADDOPTS", INNER_ADDOPTS)
    pytester.makepyfile(qgmodels=MODELS, shop=APP)
    pytester.syspathinsert()
    (pytester.path / ".git").mkdir()  # the project's root
    (pytester.path / "tests" / "utils").mkdir(parents=True)
    (pytester.path / "tests" / "utils" / "client.py").write_text(
        "def names(session):\n"
        "    from qgmodels import Order\n"
        "    return [o.customer.name for o in session.query(Order).all()]\n"
    )
    (pytester.path / "tests" / "test_a.py").write_text(
        "from qgmodels import make_sync_session\n"
        "from utils.client import names\n"
        "\n"
        "\n"
        "def test_helper():\n"
        "    assert names(make_sync_session())\n"
    )
    if layout == "ini in tests":
        (pytester.path / "tests" / "pytest.ini").write_text("[pytest]\n")
        result = pytester.runpytest("tests")
    else:
        monkeypatch.chdir(pytester.path / "tests")
        result = pytester.runpytest()
    result.stdout.fnmatch_lines([f"rootdir: {pytester.path / 'tests'}*"])
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(SUMMARY)


def test_a_conftest_client_calling_the_application_is_the_application(
    project: Any,
) -> None:
    project.makeconftest(
        """
        import pytest
        from shop import customer_names


        class Client:
            def get(self, session):
                return customer_names(session)


        @pytest.fixture
        def client():
            return Client()
        """
    )
    project.makepyfile(
        test_a="""
        from qgmodels import make_sync_session


        def test_client(client):
            assert client.get(make_sync_session())
        """
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(
        ["*first at shop.py:*in customer_names", "*called from conftest.py:*in get"]
    )


def test_a_factory_module_is_test_code(project: Any) -> None:
    pytest.importorskip("factory")
    project.makepyfile(
        seeding="""
        import factory
        from factory.alchemy import SQLAlchemyModelFactory
        from sqlalchemy import select
        from qgmodels import Customer, Order


        class OrderFactory(SQLAlchemyModelFactory):
            class Meta:
                model = Order
                sqlalchemy_session_persistence = "flush"

            @factory.lazy_attribute
            def customer_id(self):
                session = OrderFactory._meta.sqlalchemy_session
                stmt = select(Customer).where(Customer.name == "customer 1")
                return session.scalars(stmt).first().id
        """
    )
    project.makepyfile(
        test_a="""
        from qgmodels import make_sync_session
        from seeding import OrderFactory


        def test_seed():
            session = make_sync_session()
            OrderFactory._meta.sqlalchemy_session = session
            OrderFactory.create_batch(6)
        """
    )
    result = project.runpytest()
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(SUMMARY)
    result = project.runpytest("-o", "queryguard_test_code=fail")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*first at seeding.py:*in customer_id"])


def test_an_ignore_pattern_for_test_code_is_not_stale(project: Any) -> None:
    project.makepyfile(test_a=TEST_LOOP)
    project.makeini(
        "[pytest]\nqueryguard_ignore =\n    relationship-load * file=test_a.py\n"
    )
    result = project.runpytest()
    result.assert_outcomes(passed=1)
    result.stdout.no_fnmatch_line("*queryguard: stale ignores*")
    result.stdout.no_fnmatch_line("*in test code left out*")


def test_strict_mode_does_not_raise_in_test_code(project: Any) -> None:
    project.makepyfile(test_a=TEST_LOOP)
    project.runpytest("--queryguard-strict").assert_outcomes(passed=1)
    result = project.runpytest("--queryguard-strict", "-o", "queryguard_test_code=fail")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*NPlusOneDetected*"])


def test_the_json_file_leaves_them_out(project: Any) -> None:
    project.makepyfile(test_a=TEST_LOOP)
    project.runpytest("--queryguard-json=qg.json").assert_outcomes(passed=1)
    data = json.loads((project.path / "qg.json").read_text())
    assert data["tests"]["test_a.py::test_loop"]["findings"] == []


def test_the_summary_adds_up_the_workers(project: Any) -> None:
    pytest.importorskip("xdist")
    project.makepyfile(
        test_a=TEST_LOOP, test_b=TEST_LOOP.replace("test_loop", "test_other")
    )
    result = project.runpytest("-n", "2", "-p", "no:cacheprovider")
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(
        [
            "2 N+1 findings in test code left out (2 tests): *",
            "To see them: *",
            "Why: *",
            "  test_a.py::test_loop",
            "  test_b.py::test_other",
        ]
    )


# ------------------------------------------------- calls on separate lines


def test_lookups_on_separate_lines_are_no_loop(project: Any) -> None:
    project.makepyfile(
        test_a="""
        from qgmodels import make_sync_session
        from shop import lookup


        def test_lines():
            session = make_sync_session()
            lookup(session, "c1")
            lookup(session, "c2")
            lookup(session, "c3")
            lookup(session, "c4")
            lookup(session, "c5")
        """
    )
    project.runpytest().assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("body", "reported"),
    [
        # a loop of the test, one lookup per call of the application: the
        # test code's (detectors._driven), left out by default
        ("    for name in NAMES:\n        lookup(session, name)", False),
        ("    lookups(session, NAMES)", True),
        # four passes of a loop and a run on a line of its own: four runs
        ("    lookup(session, 'c0')\n    lookups(session, NAMES[:4])", False),
        # the application's loop, twice per pass of the test's loop
        ("    for name in NAMES[:3]:\n        lookups(session, [name, name])", True),
    ],
    ids=[
        "loop-in-the-test",
        "loop-in-the-application",
        "loop-and-one-line",
        "both-loops",
    ],
)
def test_a_loop_is_reported(project: Any, body: str, reported: bool) -> None:
    project.makepyfile(
        test_a="from qgmodels import make_sync_session\n"
        "from shop import lookup, lookups\n\n"
        "NAMES = ['c1', 'c2', 'c3', 'c4', 'c5']\n\n\n"
        "def test_loop():\n"
        "    session = make_sync_session()\n" + body + "\n"
    )
    result = project.runpytest()
    if not reported:
        result.assert_outcomes(passed=1)
        return
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*the same statement ran [56] times*"])


def test_a_loop_of_the_test_is_the_test_codes(project: Any) -> None:
    # Each pass calls the application once, and the application runs the
    # lookup once: no loop of the application. It is the test code's
    # repetition: counted at the end with "off", a warning with "warn", and
    # a failure, as before 1.1.0, with "fail".
    project.makepyfile(
        test_a="from qgmodels import make_sync_session\n"
        "from shop import lookup\n\n\n"
        "def test_loop():\n"
        "    session = make_sync_session()\n"
        "    for name in ['c1', 'c2', 'c3', 'c4', 'c5']:\n"
        "        lookup(session, name)\n"
    )
    result = project.runpytest()
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["*1 N+1 finding in test code left out*"])
    result = project.runpytest("-o", "queryguard_test_code=warn")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(
        [
            "*QueryGuardWarning: queryguard: N+1 detected*",
            "*the same statement ran 5 times*",
        ]
    )
    result = project.runpytest("-o", "queryguard_test_code=fail")
    result.assert_outcomes(failed=1)


REQUESTS = """
from qgmodels import make_sync_session
from shop import order_page


def test_requests():
    session = make_sync_session()
    assert order_page(session, 10)
    assert order_page(session, 11)
    assert order_page(session, 20)
    assert order_page(session, 21)
    assert order_page(session, 30)
"""


def test_requests_on_separate_lines_share_a_session(project: Any) -> None:
    project.makepyfile(test_a=REQUESTS)
    project.runpytest().assert_outcomes(passed=1)


def test_strict_mode_counts_the_lazy_loads_of_all_lines(project: Any) -> None:
    project.makepyfile(test_a=REQUESTS)
    result = project.runpytest("--queryguard-strict")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*NPlusOneDetected*Order.customer*"])


def test_requests_in_a_loop_of_the_test_are_the_test_codes(project: Any) -> None:
    # each request reads the customer of its one order: once per call
    project.makepyfile(
        test_a="""
        from qgmodels import make_sync_session
        from shop import order_page


        def test_requests():
            session = make_sync_session()
            for order_id in [10, 11, 20, 21, 30]:
                assert order_page(session, order_id)
        """
    )
    result = project.runpytest()
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["*N+1 findings in test code left out*"])
    result = project.runpytest("-o", "queryguard_test_code=fail")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*Order.customer was lazy-loaded*"])


@pytest.mark.parametrize(
    "body",
    [
        # two lookups per call, on separate lines of the application
        "    for name in ['c1', 'c2', 'c3']:\n        lookup_twice(session, name, 'c0')",
        # the orders of two customers per call, read on separate lines, each
        # pass in a Session of its own (the collections are not loaded yet)
        (
            "    for first, second in [(1, 2), (2, 3), (3, 1)]:\n"
            "        order_counts(make_sync_session(), first, second)"
        ),
    ],
    ids=["statement", "lazy-load"],
)
def test_a_loop_of_the_test_over_calls_on_separate_lines_is_the_test_codes(
    project: Any, body: str
) -> None:
    # pretalx: a loop of the test releases six schedules, and each release
    # reads the talks of two schedules on lines of their own: three passes
    # times two runs, no loop of the application
    project.makepyfile(
        test_a="from qgmodels import make_sync_session\n"
        "from shop import lookup_twice, order_counts\n\n\n"
        "def test_loop():\n"
        "    session = make_sync_session()\n" + body + "\n"
    )
    result = project.runpytest()
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["*N+1 finding* in test code left out*"])
    result = project.runpytest("-o", "queryguard_test_code=fail")
    result.assert_outcomes(failed=1)


def test_a_loop_of_the_application_that_calls_a_method_per_item(project: Any) -> None:
    # each call reads the customer of two orders in two functions, called from
    # one line of a loop of the application: its N+1, not two separate lines
    project.makepyfile(
        test_a="""
        from qgmodels import make_sync_session
        from shop import describe


        def test_loop():
            for ids in [(10, 20), (11, 21), (30, 20)]:
                describe(make_sync_session(), ids)
        """
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*Order.customer was lazy-loaded*"])


SETTINGS = """
from sqlalchemy import select
from qgmodels import Customer


def setting(session, name):
    # a settings store that reads its rows again on every access
    for _ in range(2):
        session.scalars(select(Customer).where(Customer.name == name)).first()
    return name
"""

STRAIGHT_LINE = """
import os
import sys
# absolute: Python 3.10 keeps the import finder of a relative entry
# across runs, so it would look in the previous test's directory
sys.path.insert(0, os.path.abspath("venv/lib/site-packages"))
from fakesettings import setting
from qgmodels import make_sync_session


def test_settings():
    session = make_sync_session()
    assert setting(session, "c1")
    assert setting(session, "c2")
    assert setting(session, "c3")
"""


def test_an_installed_library_the_test_calls_is_the_test_codes(project: Any) -> None:
    # pretalx: the test reads a setting on several lines, and the settings
    # library reads the store again each time. No line of the project runs:
    # the library is not the application, as the ORM is not
    installed = project.path / "venv" / "lib" / "site-packages"
    (installed / "fakesettings").mkdir(parents=True)
    (installed / "fakesettings" / "__init__.py").write_text(SETTINGS)
    project.makepyfile(test_a=STRAIGHT_LINE)
    result = project.runpytest()
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(SUMMARY)
    # the project's own package installed into site-packages (tox) is the
    # application, with no line of "your code" on the stack
    (project.path / "src" / "fakesettings").mkdir(parents=True)
    (project.path / "src" / "fakesettings" / "__init__.py").write_text(SETTINGS)
    result = project.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*the same statement ran 6 times*"])
    result.stdout.no_fnmatch_line("*in test code left out*")


@pytest.mark.parametrize(
    ("body", "reported"),
    [
        ("    for name in NAMES:\n        lookup(session, name)", False),
        ("    for name in NAMES[:3]:\n        lookups(session, [name, name])", True),
    ],
    ids=["once-per-pass", "a-loop-per-pass"],
)
def test_a_loop_of_the_test_into_the_installed_application(
    project: Any, body: str, reported: bool
) -> None:
    # the test's line calls the installed application directly: each call of
    # it is a pass, as when the application is not installed
    installed = project.path / "venv" / "lib" / "site-packages"
    installed.mkdir(parents=True)
    (installed / "installedshop.py").write_text(APP)
    (project.path / "src").mkdir()
    (project.path / "src" / "installedshop.py").write_text(APP)
    project.makepyfile(
        test_a="import os\n"
        "import sys\n"
        "sys.path.insert(0, os.path.abspath('venv/lib/site-packages'))\n"
        "from installedshop import lookup, lookups\n"
        "from qgmodels import make_sync_session\n\n"
        "NAMES = ['c1', 'c2', 'c3', 'c4', 'c5']\n\n\n"
        "def test_loop():\n"
        "    session = make_sync_session()\n" + body + "\n"
    )
    result = project.runpytest()
    if reported:
        result.assert_outcomes(failed=1)
        result.stdout.fnmatch_lines(["*the same statement ran 6 times*"])
    else:
        result.assert_outcomes(passed=1)
        result.stdout.fnmatch_lines(SUMMARY)


# ------------------------------------------------------------ the classes


def test_test_code_classifies_files(tmp_path: Path) -> None:
    root = tmp_path / "project"
    code = callsite.TestCode(str(root))
    code.add_files([str(root / "app" / "test_views.py")])
    frame = SimpleNamespace(f_globals={"__name__": "x"})

    def classify(*parts: str) -> bool:
        return code.classify(str(root.joinpath(*parts)), frame)  # type: ignore[arg-type]

    assert classify("app", "test_views.py")  # a collected test module
    assert classify("app", "conftest.py")
    assert classify("tests", "factories.py")
    assert classify("src", "app", "test", "helpers.py")
    assert not classify("app", "views.py")
    assert not classify("app", "testing.py")
    assert not classify("tests.py")  # a module, not a folder
    # a tests folder outside the rootdir
    assert not code.classify(str(tmp_path / "tests" / "app.py"), frame)  # type: ignore[arg-type]
    # the rootdir is the tests folder of a project: everything below it
    tests = tmp_path / "tests"
    tests.mkdir()
    client = str(tests / "utils" / "client.py")
    # ... not without a project root above it (an application copied to /tests)
    assert not callsite.TestCode(str(tests)).classify(client, frame)  # type: ignore[arg-type]
    (tmp_path / "pyproject.toml").write_text("")
    assert callsite.TestCode(str(tests)).classify(client, frame)  # type: ignore[arg-type]
    # ... and not when it is a project's root itself, a repository named "test"
    repo = tmp_path / "test"
    (repo / ".git").mkdir(parents=True)
    assert not callsite.TestCode(str(repo)).classify(
        str(repo / "app" / "views.py"),
        frame,  # type: ignore[arg-type]
    )


def test_an_installed_package_may_be_the_application(tmp_path: Path) -> None:
    root = tmp_path / "project"
    (root / "src" / "shop").mkdir(parents=True)
    (root / "src" / "shop" / "__init__.py").write_text("")
    (root / "tools.py").write_text("")
    installed = "/venv/lib/python3.13/site-packages/"
    old = callsite.swap_test_code(callsite.TestCode(str(root)))
    try:
        # the project, installed from its source in the rootdir (tox)
        assert callsite._may_be_the_application(installed + "shop/views.py")
        assert callsite._may_be_the_application(installed + "tools.py")
        # a framework that runs the project's declarations
        assert callsite._may_be_the_application(installed + "fastapi/routing.py")
        assert callsite._may_be_the_application(
            installed + "graphql/execution/execute.py"
        )
        # a library the code uses: a settings store, an audit log
        assert not callsite._may_be_the_application(installed + "hierarkey/proxy.py")
        assert not callsite._may_be_the_application(installed + "auditlog/models.py")
    finally:
        callsite.swap_test_code(old)
    # the folders of the rootdir that hold no Python are no packages
    (root / "docs").mkdir()
    (root / "docs" / "index.md").write_text("")
    assert "docs" not in callsite.TestCode(str(root)).packages()  # type: ignore[operator]
    # without a rootdir, any installed package
    old = callsite.swap_test_code(callsite.TestCode())
    try:
        assert callsite._may_be_the_application(installed + "hierarkey/proxy.py")
    finally:
        callsite.swap_test_code(old)


def test_a_distribution_installed_from_the_project_is_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a package of a monorepo, installed non-editable from a folder of the
    # project that is not its src (PEP 610's direct_url.json says where from)
    root = tmp_path / "repo"
    (root / "packages" / "shop").mkdir(parents=True)
    site = tmp_path / "site-packages"
    for name, origin in (("shop", root / "packages" / "shop"), ("other", tmp_path)):
        info = site / f"{name}-1.0.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Name: {name}\nVersion: 1.0\n")
        (info / "top_level.txt").write_text(f"{name}\n")
        url = json.dumps({"url": origin.as_uri(), "dir_info": {}})
        (info / "direct_url.json").write_text(url)
    monkeypatch.syspath_prepend(str(site))
    packages = callsite.TestCode(str(root)).packages()
    assert packages is not None
    assert "shop" in packages
    assert "other" not in packages


def test_a_factory_class_makes_its_module_test_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = type("BaseFactory", (), {})
    monkeypatch.setitem(sys.modules, "factory.base", SimpleNamespace(BaseFactory=base))
    own = type("UserFactory", (base,), {"__module__": "myfactories"})
    imported = type("UserFactory", (base,), {"__module__": "elsewhere"})
    assert callsite._defines_factory({"__name__": "myfactories", "U": own})
    assert not callsite._defines_factory({"__name__": "myfactories", "U": imported})
    assert not callsite._defines_factory({"__name__": "myfactories", "n": 1})


def test_find_origin_tells_the_test_lines_apart(tmp_path: Path) -> None:
    test_file = str(Path(__file__).resolve())
    code = callsite.TestCode(str(tmp_path))
    code.add_files([test_file])
    old = callsite.swap_test_code(code)
    try:
        here = callsite.find_origin()
        in_app = _app_call()
    finally:
        callsite.swap_test_code(old)
    # every frame is this test module: the test's own
    assert here.test_code and here.entry is None
    assert here.path is not None and here.path[0][0] == test_file
    # through a frame of another file: the application's, entered from here
    assert not in_app.test_code
    assert in_app.entry is not None
    assert all(filename == test_file for filename, *_ in in_app.entry)
    assert in_app.path is not None and in_app.path[0][0] != test_file


def _app_call() -> callsite.Origin:
    namespace: dict[str, Any] = {"callsite": callsite}
    exec(  # noqa: S102  # an application frame: a file that is no test code
        compile("def app():\n    return callsite.find_origin()\n", os.devnull, "exec"),
        namespace,
    )
    origin: callsite.Origin = namespace["app"]()
    return origin


def test_an_installed_application_called_from_the_test_is_reported(
    project: Any,
) -> None:
    # installed non-editable: its frames are in site-packages, not test code
    installed = project.path / "venv" / "lib" / "site-packages"
    installed.mkdir(parents=True)
    (installed / "installedshop.py").write_text(APP)
    # the project's source, as tox installs it from
    (project.path / "src").mkdir()
    (project.path / "src" / "installedshop.py").write_text(APP)
    project.makepyfile(
        test_a="""
        import os
        import sys
        # absolute: Python 3.10 keeps the import finder of a relative entry
        # across runs, so it would look in the previous test's directory
        sys.path.insert(0, os.path.abspath("venv/lib/site-packages"))
        from installedshop import customer_names
        from qgmodels import make_sync_session


        def test_app():
            assert customer_names(make_sync_session())
        """
    )
    result = project.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*Order.customer was lazy-loaded*"])
    result.stdout.no_fnmatch_line("*in test code left out*")


@pytest.mark.parametrize(
    "package", ["model_bakery", "model_mommy", "mixer", "django_dynamic_fixture"]
)
def test_an_installed_test_data_builder_is_a_test_tool(
    project: Any, package: str
) -> None:
    # model_bakery, mixer, django-dynamic-fixture: a loop of the test through
    # one of them is the test's own, as through factory_boy
    installed = project.path / "venv" / "lib" / "site-packages"
    (installed / package).mkdir(parents=True)
    (installed / package / "__init__.py").write_text(
        "from sqlalchemy import select\n"
        "from qgmodels import Customer\n\n\n"
        "def make(session, names):\n"
        "    for name in names:\n"
        "        session.scalars(select(Customer).where(Customer.name == name)).first()\n"
    )
    project.makepyfile(
        test_a=f"""
        import os
        import sys
        # absolute: Python 3.10 keeps the import finder of a relative entry
        # across runs, so it would look in the previous test's directory
        sys.path.insert(0, os.path.abspath("venv/lib/site-packages"))
        from {package} import make
        from qgmodels import make_sync_session


        def test_make():
            make(make_sync_session(), ["c1", "c2", "c3", "c4", "c5"])
        """
    )
    result = project.runpytest()
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(SUMMARY)


def test_a_test_code_finding_keeps_its_baseline_entry(project: Any) -> None:
    project.makepyfile(test_a=TEST_LOOP)
    run = ("--queryguard-baseline=qg.json",)
    project.runpytest(
        *run, "-o", "queryguard_test_code=fail", "--queryguard-update-baseline"
    ).assert_outcomes(passed=1)
    result = project.runpytest(*run)
    result.assert_outcomes(passed=1)
    result.stdout.no_fnmatch_line("*matched no finding*")


def test_an_installed_session_subclass_is_no_application(project: Any) -> None:
    # SQLModel's Session.exec() lives in site-packages: a loop of the test that
    # runs its queries through it is still the test's own
    installed = project.path / "venv" / "lib" / "site-packages"
    (installed / "fakesqlmodel").mkdir(parents=True)
    (installed / "fakesqlmodel" / "__init__.py").write_text(
        "from sqlalchemy.orm import Session as _Session\n\n\n"
        "class Session(_Session):\n"
        "    def exec(self, statement):\n"
        "        return self.execute(statement)\n"
    )
    project.makepyfile(
        test_a="""
        import os
        import sys
        # absolute: Python 3.10 keeps the import finder of a relative entry
        # across runs, so it would look in the previous test's directory
        sys.path.insert(0, os.path.abspath("venv/lib/site-packages"))
        from fakesqlmodel import Session
        from sqlalchemy import select
        from qgmodels import Customer, make_sync_session


        def test_loop():
            session = Session(make_sync_session().get_bind())
            for name in ["c1", "c2", "c3", "c4", "c5"]:
                session.exec(select(Customer).where(Customer.name == name)).first()
        """
    )
    result = project.runpytest()
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(SUMMARY)


def test_an_update_adds_no_test_code_finding_to_the_baseline(project: Any) -> None:
    project.makepyfile(test_a=TEST_LOOP)
    run = ("--queryguard-baseline=qg.json",)
    project.runpytest(*run, "--queryguard-update-baseline").assert_outcomes(passed=1)
    assert "test_loop" not in (project.path / "qg.json").read_text()
    # so fail reports it, instead of finding it in the baseline
    result = project.runpytest(*run, "-o", "queryguard_test_code=fail")
    result.assert_outcomes(failed=1)


def test_warn_gives_test_code_findings_their_patch(project: Any) -> None:
    project.makepyfile(test_a=TEST_LOOP)
    result = project.runpytest(
        "-o", "queryguard_test_code=warn", "--queryguard-write-patch=qg.patch"
    )
    result.assert_outcomes(passed=1, warnings=1)
    assert "joinedload(Order.customer)" in (project.path / "qg.patch").read_text()


def test_the_summary_names_five_tests_and_counts_the_rest() -> None:
    left_out = {f"test_x.py::test_{n}": 1 for n in range(7)}
    left_out["test_x.py::test_0"] = 3
    lines = format_test_code_summary(left_out)
    assert lines[0].startswith("9 N+1 findings in test code left out (7 tests): ")
    assert lines[1].startswith("To see them: pytest -o queryguard_test_code=warn")
    assert lines[3:] == [
        "  test_x.py::test_0",
        "  test_x.py::test_1",
        "  test_x.py::test_2",
        "  test_x.py::test_3",
        "  test_x.py::test_4",
        "  and 2 more",
    ]


# ------------------------------------------------------------- async tests

ASYNC_APP = """
from qgmodels import Customer
from sqlalchemy import select


async def lookup(session, name):
    return await session.scalar(select(Customer).where(Customer.name == name))


async def lookups(session, names):
    return [await lookup(session, name) for name in names]
"""

ASYNC_TEST = """
import asyncio

from ashop import lookup, lookups
from qgmodels import Base
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

NAMES = ["c1", "c2", "c3", "c4", "c5", "c6"]


async def one(session, names):
    for name in names:
        await lookup(session, name)


async def some(session, names):
    await lookups(session, names)


def test_loop():
    async def main():
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as session, AsyncSession(engine) as other:
            BODY
        await engine.dispose()

    asyncio.run(main())
"""


@pytest.mark.parametrize(
    ("body", "reported"),
    [
        ("await one(session, NAMES)", False),
        ("await asyncio.gather(one(session, NAMES), one(other, NAMES))", False),
        ("await some(session, NAMES)", True),
        # the statements of two calls of the application in turns: each is
        # still one call, with a loop of its own
        ("await asyncio.gather(some(session, NAMES), some(other, NAMES))", True),
        (
            "many = [AsyncSession(engine) for _ in range(300)]; "
            + "await asyncio.gather(*[some(s, NAMES) for s in many])",
            True,
        ),
    ],
    ids=[
        "test-loop",
        "test-loops-in-turns",
        "app-loop",
        "app-loops-in-turns",
        "many-app-loops-in-turns",
    ],
)
def test_a_loop_of_awaits(project: Any, body: str, reported: bool) -> None:
    project.makepyfile(ashop=ASYNC_APP, test_a=ASYNC_TEST.replace("BODY", body))
    # a process of its own: pytester imports greenlet again for each session
    # in this one, and the stack of the awaiting code is lost
    result = project.runpytest_subprocess()
    if reported:
        result.assert_outcomes(failed=1)
        result.stdout.fnmatch_lines(["*the same statement ran * times*"])
    else:
        result.assert_outcomes(passed=1)
        result.stdout.fnmatch_lines(["*1 N+1 finding in test code left out*"])
