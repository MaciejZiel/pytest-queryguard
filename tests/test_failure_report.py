from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from pytest_queryguard import (
    backends,
    django_backend,
    errors,
    listeners,
    plugin,
    record_queries,
)
from pytest_queryguard.collector import QueryCollector, pop, push
from pytest_queryguard.messages import disabled_warning, format_failure
from pytest_queryguard.warnings import QueryGuardInternalWarning

# pytester runs sessions in-process, so the outer plugin sees their queries too.
pytestmark = pytest.mark.allow_nplusone
_quiet = pytest.mark.filterwarnings(
    "ignore::pytest_queryguard.warnings.QueryGuardInternalWarning"
)

MODELS = (Path(__file__).parent / "models.py").read_text()

BROKEN_CALLSITE = """
import pytest
from pytest_queryguard import listeners


@pytest.fixture(autouse=True)
def _broken(monkeypatch):
    def boom():
        raise RuntimeError("callsite broke")

    monkeypatch.setattr(listeners, "find_callsite", boom)
    monkeypatch.setattr(listeners, "find_site_origin", boom)
"""

PLAIN_GET = """
from qgmodels import Customer, make_sync_session


def test_first():
    make_sync_session().get(Customer, 1)


def test_second():
    make_sync_session().get(Customer, 1)
"""

LAZY_LOAD = """
from qgmodels import Order, make_sync_session


def test_loop():
    session = make_sync_session()
    for order in session.query(Order).all():
        _ = order.customer.name
"""


@pytest.fixture
def project(pytester: pytest.Pytester) -> pytest.Pytester:
    pytester.makepyfile(qgmodels=MODELS)
    return pytester


@pytest.fixture(autouse=True)
def _clean_error() -> Iterator[None]:
    yield
    listeners._reset_for_tests()


def test_summary_names_the_statement_listener(project: pytest.Pytester) -> None:
    project.makeconftest(BROKEN_CALLSITE)
    project.makepyfile(test_a=PLAIN_GET)
    result = project.runpytest()
    result.assert_outcomes(passed=2, warnings=1)
    result.stdout.fnmatch_lines(
        [
            "*queryguard: measurement stopped*",
            "pytest-queryguard stopped measuring after an error in the *listener*:",
            "  RuntimeError: callsite broke",
            "  raised at conftest.py:*in boom",
            "Your tests were not affected.*",
        ]
    )


@_quiet
def test_orm_listener_failure_is_named() -> None:
    class Options:
        _for_refresh_state = False

        @property
        def _current_path(self) -> None:
            raise RuntimeError("path broke")

    context = SimpleNamespace(
        execution_options={},
        invoked_statement=SimpleNamespace(
            _propagate_attrs={"compile_state_plugin": "orm"},
            _compile_options=Options(),
        ),
    )
    collector = QueryCollector()
    push(collector)
    try:
        listeners._on_cursor_execute(None, None, "SELECT 1", (), context, False)
    finally:
        pop(collector)
    failure = listeners.internal_failure()
    assert failure is not None
    assert failure.source == "before_cursor_execute listener (statements)"
    assert failure.summary == "RuntimeError: path broke"


def test_summary_appears_once_per_session(project: pytest.Pytester) -> None:
    project.makeconftest(BROKEN_CALLSITE)
    project.makepyfile(test_a=PLAIN_GET)
    result = project.runpytest()
    assert result.stdout.str().count("queryguard: measurement stopped") == 1


def test_summary_without_the_report_flag_and_with_it(
    project: pytest.Pytester,
) -> None:
    project.makeconftest(BROKEN_CALLSITE)
    project.makepyfile(test_a=PLAIN_GET)
    result = project.runpytest("--queryguard-report")
    result.stdout.fnmatch_lines(
        ["*queryguard report*", "*queryguard: measurement stopped*"]
    )
    assert result.stdout.str().count("queryguard: measurement stopped") == 1


def test_no_summary_without_an_error(project: pytest.Pytester) -> None:
    project.makepyfile(test_a=PLAIN_GET)
    result = project.runpytest()
    result.assert_outcomes(passed=2)
    result.stdout.no_fnmatch_line("*measurement stopped*")


def test_failure_in_the_analysis_is_named(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise ValueError("detect broke")

    monkeypatch.setattr(plugin, "detect", boom)
    project.makepyfile(test_a=LAZY_LOAD)
    result = project.runpytest()
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(
        [
            "*QueryGuardInternalWarning*detect broke*(N+1 analysis)*",
            "*error in the N+1 analysis:*",
            "  ValueError: detect broke",
        ]
    )


@_quiet
def test_failing_transaction_listener_is_named() -> None:
    def boom(*args: object) -> None:
        raise RuntimeError("catalog broke")

    listeners._guarded(boom, "commit")(object())
    failure = listeners.internal_failure()
    assert failure is not None
    assert failure.source == "commit listener (catalog cache)"
    assert failure.summary == "RuntimeError: catalog broke"
    assert failure.raised_at is not None and failure.raised_at.endswith("in boom")


@_quiet
def test_first_failure_wins() -> None:
    listeners.record_error(RuntimeError("one"), "first step")
    listeners.record_error(RuntimeError("two"), "second step")
    failure = listeners.internal_failure()
    assert failure is not None and failure.source == "first step"


@_quiet
def test_failure_without_a_source_is_unknown() -> None:
    previous = listeners.swap_error(RuntimeError("set from outside"))
    try:
        failure = listeners.internal_failure()
        assert failure is not None
        assert failure.source == "unknown"
        assert failure.raised_at is None  # never raised, so no traceback
    finally:
        listeners.swap_error(previous)


def test_no_failure_without_an_error() -> None:
    assert listeners.internal_failure() is None


def test_format_failure_without_a_location() -> None:
    failure = listeners.Failure("a step", ValueError("x"), None)
    lines = format_failure(failure)
    assert lines[:2] == [
        "pytest-queryguard stopped measuring after an error in the a step:",
        "  ValueError: x",
    ]
    assert not any("raised at" in line for line in lines)


@pytest.mark.parametrize("version", ["1.4.54", "1.3.24", "2.0.12", "2.0.0b4", "0.9"])
def test_an_old_sqlalchemy_is_refused(version: str) -> None:
    module = ModuleType("sqlalchemy")
    module.__version__ = version  # type: ignore[attr-defined]
    with pytest.raises(errors.UnsupportedVersion) as raised:
        backends._check_sqlalchemy_version(module)
    assert (raised.value.found, raised.value.needed) == (version, "2.0.13")


@pytest.mark.parametrize("version", [(3, 2, 25, "final", 0), (4, 2, 0), (5, 1, 9)])
def test_an_old_django_is_refused(version: tuple[object, ...]) -> None:
    module = SimpleNamespace(VERSION=version)
    with pytest.raises(errors.UnsupportedVersion) as raised:
        django_backend._check_django_version(module)
    found = ".".join(str(part) for part in version[:3])
    assert (raised.value.library, raised.value.found) == ("Django", found)
    assert raised.value.needed == "5.2"


@pytest.mark.parametrize(
    "version", [(5, 2, 0, "final", 0), (6, 1, 0, "alpha", 0), (7, 0), ("x",), None]
)
def test_a_supported_or_unknown_django_is_let_through(
    version: tuple[object, ...] | None,
) -> None:
    django_backend._check_django_version(SimpleNamespace(VERSION=version))


@pytest.mark.parametrize(
    "version", ["2.0.13", "2.0.50", "2.1.0b2", "2.1.10", "3.0.0", "dev", None]
)
def test_a_supported_or_unknown_sqlalchemy_is_let_through(version: str | None) -> None:
    module = ModuleType("sqlalchemy")
    if version is not None:
        module.__version__ = version  # type: ignore[attr-defined]
    backends._check_sqlalchemy_version(module)


def test_an_old_sqlalchemy_stops_measuring_before_any_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = ModuleType("sqlalchemy")
    old.__version__ = "1.4.54"  # type: ignore[attr-defined]
    imported: list[str] = []
    monkeypatch.setattr(backends, "_sqlalchemy_installed", False)
    monkeypatch.setitem(sys.modules, "sqlalchemy", old)
    monkeypatch.setattr(backends, "_module", imported.append)
    backends._sqlalchemy()
    failure = errors.internal_failure()
    # cleared before the plugin's own teardown sees it and warns
    errors.reset()
    assert imported == []
    assert failure is not None
    assert isinstance(failure.error, errors.UnsupportedVersion)
    assert failure.source == "SQLAlchemy listeners (install)"


def test_format_failure_asks_for_an_upgrade_not_a_bug_report() -> None:
    error = errors.UnsupportedVersion("SQLAlchemy", "1.4.54", "2.0.13")
    lines = format_failure(errors.Failure("a step", error, None))
    assert lines == [
        (
            "pytest-queryguard needs SQLAlchemy 2.0.13 or newer; this environment "
            "has SQLAlchemy 1.4.54."
        ),
        (
            "No test was checked for N+1 queries, budgets or missing indexes "
            "through SQLAlchemy."
        ),
        "Upgrade SQLAlchemy, or run without the plugin (-p no:queryguard).",
    ]


def test_the_warning_for_an_old_version_is_not_an_internal_error() -> None:
    error = errors.UnsupportedVersion("SQLAlchemy", "1.4.54", "2.0.13")
    failure = errors.Failure("SQLAlchemy listeners (install)", error, None)
    assert disabled_warning(error, failure) == (
        "pytest-queryguard disabled itself: SQLAlchemy 1.4.54 is older than 2.0.13"
    )
    bug = RuntimeError("boom")
    assert disabled_warning(bug, errors.Failure("a step", bug, None)) == (
        "pytest-queryguard disabled itself after an internal error: "
        "RuntimeError('boom') (a step)"
    )


def test_a_query_log_of_an_old_sqlalchemy_asks_for_an_upgrade() -> None:
    upgrade = (
        "pytest-queryguard needs SQLAlchemy 2.0.13 or newer; this environment "
        "has SQLAlchemy 1.4.54"
    )
    try:
        with (
            pytest.warns(QueryGuardInternalWarning, match=upgrade),
            record_queries() as log,
        ):
            errors.fail(
                errors.UnsupportedVersion("SQLAlchemy", "1.4.54", "2.0.13"),
                "SQLAlchemy listeners (install)",
            )
        with pytest.raises(RuntimeError) as raised:
            log.assert_no_nplusone()
    finally:
        # cleared before the plugin's own teardown sees it and warns
        errors.reset()
    assert str(raised.value) == (
        f"the query log may be incomplete, so it cannot be checked: {upgrade}"
    )
    assert "internal error" not in str(raised.value)


def test_stopped_recording_names_an_internal_error() -> None:
    assert errors.stopped_recording(RuntimeError("boom")) == (
        "pytest-queryguard stopped recording after an internal error: "
        "RuntimeError('boom')"
    )
