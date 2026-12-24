"""N+1 detection under Django's own test runner (``manage.py test``), experimental.

``QueryGuardRunner`` is a ``DiscoverRunner`` (``TEST_RUNNER``) that measures
every test as the pytest plugin measures a test's call phase, and fails or
warns per finding; ``QueryGuardTestCase`` is a mixin that does the same for
the test cases it is mixed into, under any runner. The settings come from
``settings.QUERYGUARD``; see docs/django.md and docs/design-django-runner.md.

What is measured is what the plugin measures of a unittest test under
pytest: the test method. Not ``setUp()``, ``tearDown()`` and the cleanups
(``unittest_setup``; ``QUERYGUARD["measure_unittest_setup"] = True``
measures them too, as up to 1.4), not ``setUpClass()`` or
``setUpTestData()``, and not the database set-up of Django's test cases
(``django_backend`` records nothing inside ``_pre_setup()`` and
``_post_teardown()``).

The measurement starts in ``TestResult.startTest()`` (or in the mixin's
``run()``) and is analysed in a cleanup registered first, so it runs last,
after ``tearDown()`` and the test's own cleanups, while unittest still
reports a failure raised there as the test's failure. ``stopTest()`` ends a
measurement the cleanups never reached (a skipped test) and shows the
warnings of warn mode, after ``--buffer`` has given the output back.
"""

from __future__ import annotations

import contextlib
import inspect
import os
import sys
import unittest
import warnings
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields, replace
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ImproperlyConfigured
from django.test.runner import (
    DiscoverRunner,
    ParallelTestSuite,
    RemoteTestResult,
    RemoteTestRunner,
)

from . import baseline as baselines
from . import blocks, queryset_len, testjson
from .backends import install
from .baseline import BaselineError, Identity, TestKey
from .callsite import (
    DEFAULT_STACK_DEPTH,
    TestCode,
    set_track_calls,
    swap_stack_depth,
    swap_test_code,
)
from .collector import QueryCollector, pop, push
from .detectors import (
    DEFAULT_COLUMN_LOAD_THRESHOLD,
    SCOPE_TEST,
    SCOPES,
    detect,
)
from .errors import internal_error, internal_failure, record_error, swap_error
from .findings import KIND_QUERYSET_LEN, Finding
from .ignores import IgnoreRule, apply_rules, check_kind, parse_rules
from .messages import (
    disabled_warning,
    format_baseline_update,
    format_findings,
    format_stale_baseline,
    format_truncation,
    make_findings,
    path_error,
    shown_path,
    swap_root,
)
from .unittest_setup import SetUpPause
from .warnings import QueryGuardInternalWarning, QueryGuardWarning, warn_internal

__all__ = ["QueryGuardRunner", "QueryGuardTestCase"]

# unittest leaves the frames of a module with this global out of a failure's
# traceback: a finding is reported as its message alone, as the plugin's
# pytest.fail(pytrace=False) does.
__unittest = True

MODES = ("fail", "warn", "off")
_TEST_CODE_MODES = ("off", "warn", "fail")
_QUERYSET_LEN_MODES = ("off", "warn", "fail")  # the plugin's _EAGER_MODES
DEFAULT_MAX_EVENTS = 10_000  # the plugin's default (plugin.DEFAULT_MAX_EVENTS)
# the attribute of a test case that holds its running measurement
_ATTR = "_queryguard_measurement"


# --- settings ---------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    """``settings.QUERYGUARD``, read and checked; names as the ini options'
    without the ``queryguard_`` prefix."""

    mode: str = "fail"
    relationship_threshold: int = 2
    repeat_threshold: int = 5
    small_repeat_threshold: int | None = None
    column_load_threshold: int = DEFAULT_COLUMN_LOAD_THRESHOLD
    write_loop_threshold: int | None = None
    scope: str = SCOPE_TEST
    test_code: str = "off"
    queryset_len: str = "off"
    fail_on: tuple[str, ...] = ()
    ignore: tuple[IgnoreRule, ...] = ()
    max_events: int | None = DEFAULT_MAX_EVENTS
    stack_depth: int = DEFAULT_STACK_DEPTH
    measure_unittest_setup: bool = False
    # the path of the baseline file, relative to the current directory
    baseline: str | None = None
    # the path of the per-test JSON report, relative to the current directory;
    # the one key that is no ini option: pytest has only --queryguard-json
    json: str | None = None

    def fails(self, finding: Finding) -> bool:
        """True when the finding fails the test; else it is only a warning."""
        if self.mode != "fail":
            return False
        if finding.test_code and self.test_code != "fail":
            return False
        if finding.kind == KIND_QUERYSET_LEN and self.queryset_len != "fail":
            return False
        return not self.fail_on or any(
            fnmatchcase(finding.kind, p) for p in self.fail_on
        )


_KNOWN = frozenset(f.name for f in fields(Config))


def _bad(name: str, message: str) -> ImproperlyConfigured:
    return ImproperlyConfigured(f"QUERYGUARD[{name!r}] {message}")


def _integer(name: str, raw: object, minimum: int, *, zero: bool = False) -> int:
    value = -1
    if not isinstance(raw, bool) and isinstance(raw, int | str):
        with contextlib.suppress(ValueError):
            value = int(raw)
    if (zero and value == 0) or value >= minimum:
        return value
    allowed = f"0 or an integer >= {minimum}" if zero else f"an integer >= {minimum}"
    raise _bad(name, f"must be {allowed}, got {raw!r}")


def _choice(name: str, raw: object, choices: tuple[str, ...]) -> str:
    value = str(raw).strip().lower()
    if value not in choices:
        raise _bad(name, f"must be one of {', '.join(choices)}, got {raw!r}")
    return value


def _boolean(name: str, raw: object) -> bool:
    if not isinstance(raw, bool):
        raise _bad(name, f"must be True or False, got {raw!r}")
    return raw


def _lines(name: str, raw: object) -> list[str]:
    """A list of strings, or one string of lines, as an ini linelist."""
    if isinstance(raw, str):
        raw = raw.splitlines()
    if not isinstance(raw, list | tuple) or not all(isinstance(x, str) for x in raw):
        raise _bad(name, f"must be a list of strings, got {raw!r}")
    return [
        line.strip()
        for line in raw
        if line.strip() and not line.strip().startswith("#")
    ]


def read_config(
    raw: Mapping[str, Any] | None, overrides: Mapping[str, Any] | None = None
) -> Config:
    """The settings: ``overrides`` (the command line) over ``raw``, over the defaults.

    Raises ``ImproperlyConfigured`` for an unknown name or a bad value.
    """
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise ImproperlyConfigured(f"QUERYGUARD must be a dict, got {raw!r}")
    unknown = sorted(set(raw) - _KNOWN)
    if unknown:
        raise ImproperlyConfigured(
            f"QUERYGUARD: unknown option(s) {', '.join(map(repr, unknown))}; "
            f"known: {', '.join(sorted(_KNOWN))} (SARIF, budget files, strict "
            "mode and the index check need pytest)"
        )
    values = {**raw, **{k: v for k, v in (overrides or {}).items() if v is not None}}
    kwargs: dict[str, Any] = {}
    if "mode" in values:
        kwargs["mode"] = _choice("mode", values["mode"], MODES)
    for name in ("relationship_threshold", "repeat_threshold", "column_load_threshold"):
        if name in values:
            kwargs[name] = _integer(name, values[name], 2)
    for name in ("small_repeat_threshold", "write_loop_threshold"):
        if name in values:
            kwargs[name] = _integer(name, values[name], 2, zero=True) or None
    repeat = kwargs.get("repeat_threshold", Config.repeat_threshold)
    small = kwargs.get("small_repeat_threshold")
    if small is not None and small >= repeat:
        raise _bad(
            "small_repeat_threshold",
            f"must be lower than repeat_threshold ({repeat}), got {small}",
        )
    if "scope" in values:
        kwargs["scope"] = _choice("scope", values["scope"], SCOPES)
    if "test_code" in values:
        kwargs["test_code"] = _choice(
            "test_code", values["test_code"], _TEST_CODE_MODES
        )
    if "queryset_len" in values:
        kwargs["queryset_len"] = _choice(
            "queryset_len", values["queryset_len"], _QUERYSET_LEN_MODES
        )
    if "fail_on" in values:
        kinds = _lines("fail_on", values["fail_on"])
        for kind in kinds:
            try:
                check_kind(kind)
            except ValueError as exc:
                raise _bad("fail_on", str(exc)) from None
        kwargs["fail_on"] = tuple(kinds)
    if "ignore" in values:
        try:
            kwargs["ignore"] = parse_rules(_lines("ignore", values["ignore"]))
        except ValueError as exc:
            raise _bad("ignore", str(exc)) from None
    if "max_events" in values:
        kwargs["max_events"] = _integer("max_events", values["max_events"], 0) or None
    if "stack_depth" in values:
        kwargs["stack_depth"] = _integer("stack_depth", values["stack_depth"], 0)
    if "measure_unittest_setup" in values:
        kwargs["measure_unittest_setup"] = _boolean(
            "measure_unittest_setup", values["measure_unittest_setup"]
        )
    if "baseline" in values:
        kwargs["baseline"] = _path("baseline", values["baseline"])
    if "json" in values:
        kwargs["json"] = _path("json", values["json"])
    return Config(**kwargs)


def _path(name: str, raw: object) -> str:
    path = os.fspath(raw) if isinstance(raw, str | os.PathLike) else None
    if not isinstance(path, str) or not path.strip():
        raise _bad(name, f"must be a path, got {raw!r}")
    return path.strip()


# Options the runner's command line sets, over settings.QUERYGUARD; sent to
# the workers of --parallel that do not fork (QueryGuardParallelTestSuite).
_overrides: dict[str, Any] = {}


# --- per-process state -------------------------------------------------------


@dataclass
class _State:
    config: Config
    root: Path
    test_code: TestCode
    modules: set[str] = field(default_factory=set)
    internal_reported: bool = False
    # the baseline: None when there is none; with an update, the file as it
    # was (empty when missing or unusable: the update replaces it)
    baseline: frozenset[Identity] | None = None
    update_baseline: bool = False
    prune_baseline: bool = False
    baseline_previous_error: str | None = None
    # what the tests of this process found (baselined or not) and which ran,
    # for the stale entries and the update; a --parallel worker sends them
    # to the main process after each subsuite (_RESULTS_EVENT)
    seen: set[Identity] = field(default_factory=set)
    executed: set[TestKey] = field(default_factory=set)
    # the JSON report: its path (None without one) and the entry of each
    # test, by its pytest node id (_test_id); a worker sends its entries too
    json_path: Path | None = None
    tests: testjson.Tests = field(default_factory=dict)
    # a worker could not measure (an internal error) or send its results
    incomplete: bool = False

    def collects(self) -> bool:
        """Whether the run's results go to the main process: a baseline or a
        JSON report needs them there."""
        return self.config.mode != "off" and (
            self.baseline is not None or self.json_path is not None
        )

    def note_tests(self, tests: Iterable[Any]) -> None:
        """The files of these tests' modules are test code."""
        files: set[str] = set()
        for test in tests:
            path = _module_file(test)
            if path is not None and path not in self.modules:
                files.add(path)
        if files:
            self.modules.update(files)
            # clears the classification cache: only when a file is new
            self.test_code.add_files(files)


_state: _State | None = None
# whether _get_state() turned the queryset-len check on (see _reset_state())
_queryset_len_on = False


def _get_state() -> _State:
    """The state of this process, made on first use (each --parallel worker
    makes its own); raises ``ImproperlyConfigured`` for bad settings."""
    global _state, _queryset_len_on
    if _state is None:
        from django.conf import settings

        config = read_config(getattr(settings, "QUERYGUARD", None), _overrides)
        root = Path.cwd()
        test_code = TestCode(str(root))
        state = _State(config, root, test_code)
        # before the hooks: a bad file must leave nothing installed
        _read_baseline(
            state,
            update=bool(_overrides.get("update_baseline")),
            prune=bool(_overrides.get("prune_baseline")),
        )
        if config.json is not None:
            state.json_path = root / config.json
        if config.mode != "off" and not _plugin_active():
            # (under the pytest plugin, which measures, its own values stay)
            install()
            swap_root(root)
            swap_test_code(test_code)
            swap_stack_depth(config.stack_depth)
            set_track_calls(config.test_code != "fail")
            if config.queryset_len != "off" and not _queryset_len_on:
                queryset_len.enable()  # until _reset_state()
                _queryset_len_on = True
        _state = state
    return _state


def _read_baseline(state: _State, *, update: bool, prune: bool = False) -> None:
    """Load the baseline file into ``state``; raises ``ImproperlyConfigured``."""
    config = state.config
    if prune and update:
        raise ImproperlyConfigured(
            "--queryguard-prune-baseline and --queryguard-update-baseline "
            "cannot run together: an update already removes the entries that "
            "no longer occur"
        )
    if prune and config.baseline is None:
        raise ImproperlyConfigured(
            "--queryguard-prune-baseline needs QUERYGUARD['baseline'], the path "
            "of the baseline file"
        )
    if prune and config.mode == "off":
        raise ImproperlyConfigured(
            "--queryguard-prune-baseline cannot run with measurement off "
            "(the queryguard mode is off)"
        )
    if update and config.baseline is None:
        raise ImproperlyConfigured(
            "--queryguard-update-baseline needs QUERYGUARD['baseline'], the path "
            "of the baseline file"
        )
    if update and config.mode == "off":
        raise ImproperlyConfigured(
            "--queryguard-update-baseline cannot run with measurement off "
            "(the queryguard mode is off)"
        )
    if config.baseline is None:
        return
    path = state.root / config.baseline
    state.update_baseline = update
    state.prune_baseline = prune
    try:
        state.baseline = baselines.load(path)
    except BaselineError as exc:
        if not update:
            raise ImproperlyConfigured(
                f"QUERYGUARD['baseline']: {path_error(exc, path, state.root)}"
            ) from None
        # an update replaces a missing or unusable file
        state.baseline = frozenset()
        if path.exists():
            state.baseline_previous_error = path_error(exc, path, state.root)


def _reset_state() -> None:
    """Forget the settings of an earlier run in this process, and turn off
    the queryset-len check that run turned on."""
    global _state, _queryset_len_on
    _state = None
    if _queryset_len_on:
        _queryset_len_on = False
        queryset_len.disable()


def _module_file(test: Any) -> str | None:
    """The file of a test case's module; None for a doctest or no file."""
    name = type(test).__module__
    if (
        not isinstance(test, unittest.TestCase)
        or name == "doctest"
        or name.split(".")[0] == "unittest"  # _FailedTest, FunctionTestCase
    ):
        return None
    module = sys.modules.get(type(test).__module__)
    path = getattr(module, "__file__", None)
    return path if isinstance(path, str) else None


def _iter_tests(suite: Any) -> Iterable[Any]:
    """The test cases of a (nested) suite."""
    if isinstance(suite, unittest.TestCase):
        yield suite
        return
    try:
        children = list(suite)
    except TypeError:
        return
    for child in children:
        yield from _iter_tests(child)


def _plugin_active() -> bool:
    """Whether the pytest plugin measures this run: it measures each test then."""
    plugin = sys.modules.get("pytest_queryguard.plugin")
    return bool(getattr(plugin, "_active", None))


# --- one test ----------------------------------------------------------------


@dataclass
class _Measurement:
    collector: QueryCollector | None
    querysets: queryset_len.Tracker | None = None
    done: bool = False
    shown: list[warnings.WarningMessage] = field(default_factory=list)
    # pauses the measurement in setUp(), tearDown() and the cleanups
    set_up: SetUpPause | None = None


def _begin(test: Any) -> None:
    """Start measuring ``test``; a no-op when measuring is off or already on."""
    if not isinstance(test, unittest.TestCase) or test.__dict__.get(_ATTR) is not None:
        return
    if _plugin_active():
        return
    state = _get_state()  # ImproperlyConfigured goes on (the runner checks first)
    if state.config.mode == "off" or internal_error() is not None:
        return
    try:
        state.note_tests((test,))
        collector = QueryCollector(max_events=state.config.max_events)
        push(collector)
    except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
        record_error(exc, "start of the measurement")
        return  # reported after the test (_end)
    querysets = queryset_len.start() if queryset_len.is_enabled() else None
    measurement = _Measurement(collector, querysets)
    setattr(test, _ATTR, measurement)
    # first in, last out: after tearDown() and the test's own cleanups
    test.addCleanup(_finish, test, measurement)
    if not state.config.measure_unittest_setup:
        measurement.set_up = _leave_out_set_up(test, collector, querysets)


def _leave_out_set_up(
    test: unittest.TestCase,
    collector: QueryCollector,
    querysets: queryset_len.Tracker | None,
) -> SetUpPause | None:
    """Pause the measurement while ``test`` sets up and tears down."""

    def pause(paused: bool) -> None:
        if querysets is not None:
            # its new evaluations are not tracked; reads still count
            querysets.paused = paused

    set_up = SetUpPause(collector, lambda: pause(True), lambda: pause(False))
    try:
        set_up.install(test)
    except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
        record_error(exc, "start of the measurement")
        set_up.end()
        return None
    return set_up


def _finish(test: unittest.TestCase, measurement: _Measurement) -> None:
    """The cleanup: stop measuring, analyse, fail or note the warnings."""
    if measurement.done:
        return
    collector = _stop(measurement)
    if collector is None:
        return
    state = _get_state()
    if state.baseline is not None:
        # here, not in _begin(): a skipped test never runs its cleanups, and
        # counts as not run, as a test skipped before pytest's call phase
        try:
            key = _test_key(test, state.root)
            if key is not None:
                state.executed.add(key)
        except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
            record_error(exc, "baseline")
    # a test that failed is counted too, as under pytest
    _record_counts(test, collector, state)
    outcome = getattr(test, "_outcome", None)
    if outcome is not None and _failed_on_its_own(test, outcome):
        # A test that failed (or was skipped) is reported for its own
        # failure: no N+1 report and no baseline entry. Its entry in the JSON
        # report still lists its findings, as the plugin's does.
        if state.json_path is not None:
            _analyse(test, collector, state, measurement.querysets, json_only=True)
        return
    failing, warning = _analyse(test, collector, state, measurement.querysets)
    if failing:
        # as the plugin: the findings that only warn go under the failure
        error = test.failureException("\n\n".join([*failing, *warning]))
        error._queryguard = True  # type: ignore[attr-defined]
        raise error
    if warning:
        measurement.shown = _warn(test, warning)


_FAILED_EVENTS = frozenset(("addError", "addFailure", "addSkip"))


def _failed_on_its_own(test: unittest.TestCase, outcome: Any) -> bool:
    """Whether setUp(), the test, tearDown() or an earlier cleanup failed,
    raised, skipped or failed as expected.

    ``outcome.success`` cannot tell: unittest sets it back to True for each
    cleanup (``_Outcome.testPartExecutor``), and this runs as one. Python
    3.11 and later have given the result the failure, error or skip already,
    as the last entry of its list (a subtest's names the test as
    ``test_case``), or, in a ``--parallel`` worker, as an event; 3.10 keeps
    them on the outcome until the cleanups are done.
    """
    if not outcome.success or getattr(outcome, "expectedFailure", None):
        return True
    if getattr(outcome, "skipped", None) or any(
        error is not None for _part, error in getattr(outcome, "errors", ())
    ):
        return True  # Python 3.10; a passed subtest is there with None
    result = getattr(outcome, "result", None)
    events = getattr(result, "events", None)
    if isinstance(events, list):
        # a --parallel worker's RemoteTestResult: its lists keep nothing, its
        # events since this test's startTest are this test's
        for event in reversed(events):
            if not isinstance(event, tuple) or not event or event[0] == "startTest":
                break
            if event[0] in _FAILED_EVENTS or (
                event[0] == "addSubTest" and event[-1] is not None
            ):
                return True
    for name in ("failures", "errors", "skipped"):
        entries = getattr(result, name, None)
        if not isinstance(entries, list) or not entries:
            continue
        last = entries[-1]
        case = last[0] if isinstance(last, tuple) and last else None
        if case is test or getattr(case, "test_case", None) is test:
            return True
    return False


def _stop(measurement: _Measurement) -> QueryCollector | None:
    measurement.done = True
    if measurement.set_up is not None:
        # in the cleanups, which run paused: nothing resumes after this
        measurement.set_up.end()
    if measurement.querysets is not None:
        queryset_len.stop(measurement.querysets)  # never raises
    collector, measurement.collector = measurement.collector, None
    if collector is None:
        return None
    try:
        pop(collector)
    except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
        record_error(exc, "end of the measurement")
        return None
    return collector


def _end(test: Any) -> None:
    """After the test: end a measurement its cleanups never ran (a skip) and
    show the warnings. Drops the events: the suite keeps every test case."""
    if _state is not None:
        # here, not in the cleanup: --buffer has given stderr back, and a
        # test that failed or a measurement that never started reports too
        _report_internal_error(_state)
    measurement = getattr(test, "__dict__", {}).pop(_ATTR, None)
    if measurement is None:
        return
    if not measurement.done:
        collector = _stop(measurement)
        if (
            collector is not None
            and _state is not None
            and not getattr(type(test), "__unittest_skip__", False)
        ):
            # skipped by its decorator: pytest's call phase runs it (and
            # unittest skips it there); a skipped class it never calls
            _record_counts(test, collector, _state)
        # a skip returns before the cleanups run: drop ours, which holds the test
        cleanups = getattr(test, "_cleanups", None)
        if isinstance(cleanups, list):
            cleanups[:] = [
                cleanup
                for cleanup in cleanups
                if not (cleanup[0] is _finish and cleanup[1][1:] == (measurement,))
            ]
    for shown in measurement.shown:
        with contextlib.suppress(Exception):
            warnings.showwarning(
                shown.message, shown.category, shown.filename, shown.lineno
            )
    measurement.shown = []


def _record_counts(
    test: unittest.TestCase, collector: QueryCollector, state: _State
) -> None:
    """The test's entry in the JSON report, as the plugin's ``_record``."""
    # after an internal error the hooks stop recording: a count would be wrong
    if state.json_path is None or internal_error() is not None:
        return
    try:
        nodeid = _test_id(test, state.root)
        if nodeid is None:
            return
        testjson.record_counts(state.tests, nodeid, collector)
        # no marker under the runner: the max_queries() context manager only
        state.tests[nodeid]["max_queries_marker"] = False
    except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
        record_error(exc, "JSON report")


def _analyse(
    test: unittest.TestCase,
    collector: QueryCollector,
    state: _State,
    querysets: queryset_len.Tracker | None = None,
    *,
    json_only: bool = False,
) -> tuple[list[str], list[str]]:
    """(texts that fail the test, texts that only warn); never raises.

    ``json_only``: only record the findings in the JSON report.
    """
    if internal_error() is not None:
        return [], []
    config = state.config
    try:
        root = state.root
        sieve = blocks.Sieve()
        split = config.test_code != "fail"
        findings = make_findings(
            _detect(collector, config, sieve, False if split else None), cwd=root
        )
        left_out: list[Finding] = []
        if config.test_code == "off":
            # a repetition that test code drives (detectors._driven) is the
            # test code's, left out as under pytest
            left_out = [finding for finding in findings if finding.test_code]
            findings = [finding for finding in findings if not finding.test_code]
        if config.test_code == "warn" and _has_test_code(collector):
            findings.extend(
                replace(finding, test_code=True)
                for finding in make_findings(
                    _detect(collector, config, sieve, True), cwd=root
                )
            )
        if querysets is not None:
            findings.extend(
                queryset_len.findings(querysets, cwd=root, sieve=sieve, runner=True)
            )
        if config.ignore:
            findings = apply_rules(findings, config.ignore)[0]
            if left_out:
                left_out = apply_rules(left_out, config.ignore)[0]
        nodeid = _test_id(test, root) if state.json_path is not None else None
        if nodeid is not None:
            # after the ignores, before the baseline, as the plugin's _note_found
            testjson.record_findings(state.tests, nodeid, findings, state.baseline)
        if json_only:
            return [], []
        if state.baseline is not None:
            findings = _apply_baseline(state, findings, left_out)
        note = ""
        if collector.truncated and config.max_events is not None:
            note = "\n\n" + format_truncation(config.max_events)
        failing = [f for f in findings if config.fails(f)]
        warning = [f for f in findings if not config.fails(f)]
        return (
            [format_findings(failing, cwd=root) + note] if failing else [],
            [format_findings(warning, cwd=root) + note] if warning else [],
        )
    except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
        record_error(exc, "N+1 analysis")
        return [], []


def _apply_baseline(
    state: _State, findings: list[Finding], left_out: list[Finding]
) -> list[Finding]:
    """The findings that still count: not in the baseline, and no update run.

    Records every finding it gets for the stale entries and the update, as
    the plugin does: a test-code finding left out is recorded only when its
    entry is in the baseline (it still exists, but the run never showed it).
    """
    baseline = state.baseline or frozenset()
    state.seen.update(baselines.key(f) for f in findings)
    state.seen.update(k for k in map(baselines.key, left_out) if k in baseline)
    if state.update_baseline:
        return []
    return baselines.split(findings, baseline)[0]


def _relative_file(path: str, root: Path) -> str | None:
    """``path`` relative to the root, with ``/``; None when outside it."""
    try:
        return Path(path).relative_to(root).as_posix()
    except ValueError:
        return None


def _test_key(test: unittest.TestCase, root: Path) -> TestKey | None:
    """(root-relative file, method) of a test, as the plugin's ``_test_key``."""
    path = _module_file(test)
    if path is None:
        return None
    return _relative_file(path, root) or path, test._testMethodName


def _test_id(test: unittest.TestCase, root: Path) -> str | None:
    """The node id pytest gives the test: ``path/test_x.py::Class::method``.

    The path is the module's file relative to the root (the current
    directory, pytest's rootdir in the usual layout). unittest's dotted id
    (``package.test_x.Class.method``) when there is no such file: a module
    outside the root or without a file, a doctest, a class defined in a
    function. None for the loader's stand-in of a module that did not
    import, which pytest reports as a collection error, not a test.
    """
    if isinstance(test, unittest.loader._FailedTest):  # type: ignore[attr-defined]
        return None
    path = _module_file(test)
    file = _relative_file(path, root) if path is not None else None
    qualname = type(test).__qualname__
    if file is None or "<" in qualname:
        return test.id()
    return "::".join((file, *qualname.split("."), test._testMethodName))


def _detect(
    collector: QueryCollector,
    config: Config,
    sieve: blocks.Sieve,
    test_code: bool | None,
) -> list[Any]:
    return detect(
        collector,
        relationship_threshold=config.relationship_threshold,
        repeat_threshold=config.repeat_threshold,
        column_load_threshold=config.column_load_threshold,
        small_repeat_threshold=config.small_repeat_threshold,
        write_loop_threshold=config.write_loop_threshold,
        scope=config.scope,
        sieve=sieve,
        test_code=test_code,
    )


def _has_test_code(collector: QueryCollector) -> bool:
    """Whether any statement or load of the test ran in test code."""
    return any(
        event.test_code
        for events in (
            collector.statements,
            collector.relationship_loads,
            collector.column_loads,
        )
        for event in events
    )


def _location(test: unittest.TestCase) -> tuple[str, int]:
    """The file and line of the test method, for its warnings."""
    try:
        method = inspect.unwrap(getattr(test, test._testMethodName))
        code = method.__code__
        return code.co_filename, code.co_firstlineno
    except Exception:  # noqa: BLE001  # an odd test method: its module instead
        return _module_file(test) or "<unknown>", 1


def _warn(test: unittest.TestCase, texts: list[str]) -> list[warnings.WarningMessage]:
    """Issue each text as a ``QueryGuardWarning`` at the test; the ones the
    filters let through, to show after the test (``_end``).

    An "error" filter raises it here, in the cleanup, which fails the test as
    ``filterwarnings = error`` does under pytest; "ignore" drops it.
    """
    filename, lineno = _location(test)
    with warnings.catch_warnings(record=True) as caught:
        for text in texts:
            warning = QueryGuardWarning(text)
            # raised by an "error" filter: sent from a --parallel worker
            # without its traceback (QueryGuardRemoteTestResult)
            warning._queryguard = True  # type: ignore[attr-defined]
            warnings.warn_explicit(warning, QueryGuardWarning, filename, lineno)
    return caught


def _report_internal_error(state: _State) -> None:
    error = internal_error()
    if error is None or state.internal_reported:
        return
    state.internal_reported = True
    warn_internal(
        QueryGuardInternalWarning(disabled_warning(error, internal_failure()))
    )


# --- the test case mixin -----------------------------------------------------

if TYPE_CHECKING:
    _TestCaseBase = unittest.TestCase
else:
    _TestCaseBase = object


class QueryGuardTestCase(_TestCaseBase):
    """Measure each test of the test cases this is mixed into, under any runner.

    ``class BookTests(QueryGuardTestCase, TestCase)``. Under
    ``QueryGuardRunner`` every test is measured already; under pytest the
    plugin measures it and the mixin does nothing.
    """

    def run(self, result: unittest.TestResult | None = None) -> Any:
        _begin(self)
        try:
            return super().run(result)
        finally:
            _end(self)


# --- the runner --------------------------------------------------------------


class _GuardedResult:
    """A result class that measures every test it runs."""

    def startTest(self, test: Any) -> None:  # unittest's name
        super().startTest(test)  # type: ignore[misc]
        _begin(test)

    def stopTest(self, test: Any) -> None:  # unittest's name
        try:
            super().stopTest(test)  # type: ignore[misc]
        finally:
            # after the base class: --buffer has given stderr back
            _end(test)


class QueryGuardRemoteTestResult(_GuardedResult, RemoteTestResult):  # type: ignore[misc]
    """The result of a --parallel worker, measuring each test."""

    def addFailure(self, test: Any, err: Any) -> None:
        super().addFailure(test, _own(err))

    def addError(self, test: Any, err: Any) -> None:
        super().addError(test, _own(err))


def _own(err: Any) -> Any:
    """A failure of this module without its traceback: the report is the
    whole message, the traceback only this module's frames, and without
    tblib it could not be pickled back to the main process (the run stops)."""
    if err is not None and getattr(err[1], "_queryguard", False):
        return (err[0], err[1], None)
    return err


# The event a --parallel worker adds after the events of a subsuite: what its
# tests found and which ran, for the baseline of the main process, and their
# entries of the JSON report
_RESULTS_EVENT = "queryguard_results"


class QueryGuardRemoteTestRunner(RemoteTestRunner):  # type: ignore[misc]
    resultclass = QueryGuardRemoteTestResult

    def run(self, test: Any) -> Any:
        state = None
        try:
            state = _get_state()
            if state.config.mode != "off":
                state.note_tests(_iter_tests(test))
        except ImproperlyConfigured:
            raise
        except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
            record_error(exc, "test modules")
        if state is None or not state.collects():
            return super().run(test)
        # a worker runs several subsuites: each sends its own
        state.seen.clear()
        state.executed.clear()
        state.tests.clear()
        result = super().run(test)
        try:
            payload = {
                "seen": frozenset(state.seen),
                "executed": frozenset(state.executed),
                "tests": dict(state.tests),
                "incomplete": internal_error() is not None,
            }
        except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
            record_error(exc, "sending the results")
            payload = {"incomplete": True}
        result.events.append((_RESULTS_EVENT, payload))
        return result


def _process_setup(overrides: Mapping[str, Any]) -> None:
    """In a worker that does not fork: the options of the command line."""
    _overrides.update(overrides)


class QueryGuardParallelTestSuite(ParallelTestSuite):  # type: ignore[misc]
    runner_class = QueryGuardRemoteTestRunner
    process_setup = _process_setup

    def handle_event(self, result: Any, tests: Any, event: Any) -> None:
        if event and event[0] == _RESULTS_EVENT:
            _merge_results(event[1])
            return
        super().handle_event(result, tests, event)


def _merge_results(payload: Any) -> None:
    """In the main process: what the tests of a worker's subsuite found."""
    state = _state
    if state is None or not state.collects():
        return
    try:
        state.seen.update(payload.get("seen", ()))
        state.executed.update(payload.get("executed", ()))
        testjson.merge(state.tests, payload.get("tests", {}))
        if payload["incomplete"]:
            state.incomplete = True
    except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
        state.incomplete = True
        record_error(exc, "merging the results of a --parallel worker")


_result_classes: dict[type, type] = {}


def _guarded(base: type) -> type:
    """``base`` with the measurement mixed in; one class per base."""
    guarded = _result_classes.get(base)
    if guarded is None:
        guarded = _result_classes[base] = type(
            f"QueryGuard{base.__name__}", (_GuardedResult, base), {}
        )
    return guarded


def _wrap_run(test: unittest.TestCase) -> None:
    """Measure ``test`` whatever result class runs it, as the mixin does."""
    original = test.run

    def run(result: unittest.TestResult | None = None) -> Any:
        _begin(test)
        try:
            return original(result)
        finally:
            _end(test)

    test.run = run  # type: ignore[method-assign]


class QueryGuardRunner(DiscoverRunner):  # type: ignore[misc]
    """``DiscoverRunner`` that fails (or warns about) the N+1s of each test.

    ``TEST_RUNNER = "pytest_queryguard.django.QueryGuardRunner"``, configured
    by ``QUERYGUARD = {...}`` in the settings and ``--queryguard-mode``;
    ``--queryguard-update-baseline`` writes ``QUERYGUARD["baseline"]``, and
    ``--queryguard-json`` (or ``QUERYGUARD["json"]``) the per-test report.
    """

    parallel_test_suite = QueryGuardParallelTestSuite

    def __init__(
        self,
        *args: Any,
        queryguard_mode: str | None = None,
        queryguard_update_baseline: bool = False,
        queryguard_prune_baseline: bool = False,
        queryguard_json: str | None = None,
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        # a runner of its own (call_command("test") twice in one process):
        # the settings and the command line are read again
        _reset_state()
        _overrides.clear()
        if not _plugin_active():
            swap_error(None)  # an error of an earlier run in this process
        if queryguard_mode is not None:
            _overrides["mode"] = queryguard_mode
        if queryguard_update_baseline:
            _overrides["update_baseline"] = True
        if queryguard_prune_baseline:
            _overrides["prune_baseline"] = True
        if queryguard_json is not None:
            if isinstance(queryguard_json, str) and not queryguard_json.strip():
                raise ImproperlyConfigured("--queryguard-json needs a path")
            _overrides["json"] = queryguard_json
        self._queryguard_parallel = False
        self._queryguard_wrapped = False
        # whether the run aims at less than the whole suite, or a test module
        # did not load: for the baseline and the JSON report (_finish_run)
        self._queryguard_narrowed = False
        self._queryguard_load_failed = False
        # bad settings stop the run here, before a database is created
        _get_state()

    @classmethod
    def add_arguments(cls, parser: Any) -> None:
        super().add_arguments(parser)
        parser.add_argument(
            "--queryguard-mode",
            choices=MODES,
            default=None,
            help="pytest-queryguard: fail, warn or off; overrides QUERYGUARD['mode'].",
        )
        parser.add_argument(
            "--queryguard-update-baseline",
            action="store_true",
            default=False,
            help="pytest-queryguard: write the findings of this run to the "
            "baseline file (QUERYGUARD['baseline']) instead of failing on them.",
        )
        parser.add_argument(
            "--queryguard-prune-baseline",
            action="store_true",
            default=False,
            help="pytest-queryguard: remove the baseline entries that no longer "
            "occur and add none; the file is changed only when the run passes.",
        )
        parser.add_argument(
            "--queryguard-json",
            default=None,
            metavar="PATH",
            help="pytest-queryguard: write each test's statement counts and "
            "findings to PATH as JSON, to compare runs; overrides "
            "QUERYGUARD['json'].",
        )

    def build_suite(self, *args: Any, **kwargs: Any) -> Any:
        suite = super().build_suite(*args, **kwargs)
        state = _get_state()
        if state.baseline is not None or state.json_path is not None:
            labels = args[0] if args else kwargs.get("test_labels")
            self._queryguard_narrowed = bool(
                (labels and list(labels) != ["."])
                or self.pattern not in (None, "test*.py")
                or self.tags
                or self.exclude_tags
                or self.test_name_patterns
            )
            # a module that did not import: its tests never run
            self._queryguard_load_failed = any(
                isinstance(test, unittest.loader._FailedTest)  # type: ignore[attr-defined]
                for test in _iter_tests(suite)
            )
        if isinstance(suite, ParallelTestSuite):
            if state.config.mode != "off" and not isinstance(
                suite, QueryGuardParallelTestSuite
            ):
                # its workers would run Django's own result: nothing measured
                raise ImproperlyConfigured(
                    "pytest-queryguard: with --parallel, the parallel_test_suite "
                    "of a QueryGuardRunner subclass must subclass "
                    "pytest_queryguard.django.QueryGuardParallelTestSuite; "
                    f"{type(suite).__qualname__} does not"
                )
            # the workers measure; the main process only replays their events
            self._queryguard_parallel = True
            suite.process_setup_args = (dict(_overrides),)
        elif state.config.mode != "off" and self._own_resultclass():
            # a test runner that picks its own result class when given none
            # (xmlrunner's XMLTestRunner): measure the tests, not the result
            self._queryguard_wrapped = True
            for test in _iter_tests(suite):
                _wrap_run(test)
        if state.config.mode != "off":
            try:
                state.note_tests(_iter_tests(suite))
            except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
                record_error(exc, "test modules")
        return suite

    def _own_resultclass(self) -> bool:
        """Whether test_runner chooses its result class itself: Django gives it
        none, and its __init__ is not unittest's, which takes its class's."""
        return (
            super().get_resultclass() is None
            and getattr(self.test_runner, "__init__", None)
            is not unittest.TextTestRunner.__init__
        )

    def run_suite(self, suite: Any, **kwargs: Any) -> Any:
        try:
            result = super().run_suite(suite, **kwargs)
        except BaseException:
            # Ctrl-C (or an error of the runner): the report of the tests so
            # far, marked incomplete, as the plugin writes it
            with contextlib.suppress(Exception):
                self._finish_run(None)
            raise
        self._finish_run(result)
        return result

    def _finish_run(self, result: Any) -> None:
        """After the suite (``result`` None when it was interrupted): the
        baseline and the JSON report, and the lines that tell about them."""
        state = _state
        if state is None or (state.baseline is None and state.json_path is None):
            return
        lines: list[str] = []
        if result is None and state.update_baseline:
            lines += [
                "queryguard: baseline",
                "queryguard baseline not updated: the run was interrupted",
            ]
        if result is None and state.prune_baseline:
            lines += [
                "queryguard: baseline",
                "queryguard baseline not pruned: the run was interrupted",
            ]
        if state.baseline is not None and result is not None:
            try:
                lines += self._finish_baseline(state, result)
            except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
                record_error(exc, "baseline")
        if state.json_path is not None:
            try:
                lines += self._write_json(state, result)
            except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
                record_error(exc, "JSON report")
        _report_internal_error(state)
        if lines:
            sys.stderr.write("\n" + "\n".join(lines) + "\n")

    def _write_json(self, state: _State, result: Any) -> list[str]:
        """Write the JSON report, as the plugin's ``_write_json``; the lines
        to show at the end of the run."""
        path = state.json_path
        if path is None:
            return []
        shown = shown_path(path, state.root)
        complete = not (
            result is None
            or getattr(result, "shouldStop", False)
            or state.incomplete
            or internal_error() is not None
            or self._queryguard_load_failed
        )
        try:
            testjson.write(
                path, testjson.document(state.tests, testjson.tool_version(), complete)
            )
        except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
            return [
                "queryguard: JSON",
                f"queryguard JSON could not write {shown}: {exc}",
            ]
        count = len(state.tests)
        text = f"{shown}: {count} {'test' if count == 1 else 'tests'}"
        if not complete:
            text += " (incomplete: the run stopped early or measurement failed)"
        return ["queryguard: JSON written", text]

    def _finish_baseline(self, state: _State, result: Any) -> list[str]:
        """Write the baseline (an update) or list its stale entries: the lines
        to show at the end of the run, as the plugin's summary."""
        path = state.root / (state.config.baseline or "")
        shown = shown_path(path, state.root)
        stopped = bool(getattr(result, "shouldStop", False))
        incomplete = state.incomplete or internal_error() is not None
        before = state.baseline or frozenset()
        if state.update_baseline:
            if self._queryguard_load_failed:
                failed = "not updated: a test module could not be loaded"
            elif stopped or incomplete:
                failed = "not updated: the run stopped early or measurement failed"
            else:
                after, kept = baselines.updated(
                    before, state.seen, state.executed, self._queryguard_narrowed
                )
                try:
                    baselines.write(path, after)
                except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
                    failed = f"could not write {shown}: {exc}"
                else:
                    lines = [
                        "queryguard: baseline updated",
                        format_baseline_update(
                            shown, before, after, self._queryguard_narrowed, kept
                        ),
                    ]
                    if state.baseline_previous_error is not None:
                        lines.append(
                            f"replaced an unusable file "
                            f"({state.baseline_previous_error})"
                        )
                    return lines
            return ["queryguard: baseline", f"queryguard baseline {failed}"]
        lines = []
        if state.prune_baseline:
            if self._queryguard_load_failed:
                failed = "not pruned: a test module could not be loaded"
            elif stopped or incomplete:
                failed = "not pruned: the run stopped early or measurement failed"
            elif not result.wasSuccessful():
                failed = (
                    "not pruned: the run did not pass, and a test that fails "
                    "may not reach the N+1 its entry is for"
                )
            elif count := sum(
                len(getattr(result, name, ()))
                for name in ("skipped", "expectedFailures", "unexpectedSuccesses")
            ):
                tests = "test was" if count == 1 else "tests were"
                failed = (
                    f"not pruned: {count} {tests} skipped or expected to fail, "
                    "and an entry only they reach would go; prune on a run "
                    "where every selected test passes"
                )
            else:
                after, kept = baselines.pruned(
                    before, state.seen, state.executed, self._queryguard_narrowed
                )
                if after == before:
                    still = (
                        "entry still occurs"
                        if len(before) == 1
                        else "entries still occur"
                    )
                    return [
                        "queryguard: baseline pruned",
                        f"{shown}: nothing to prune, {len(before)} {still}",
                    ]
                try:
                    baselines.write(path, after)
                except Exception as exc:  # noqa: BLE001  # a bug here must never break the suite
                    failed = f"could not write {shown}: {exc}"
                else:
                    return [
                        "queryguard: baseline pruned",
                        format_baseline_update(
                            shown, before, after, self._queryguard_narrowed, kept
                        ),
                    ]
            # then the stale entries, as on a run without the option
            lines = ["queryguard: baseline", f"queryguard baseline {failed}"]
        if state.config.mode == "off" or incomplete:
            return lines
        partial = self._queryguard_narrowed or self._queryguard_load_failed or stopped
        stale = baselines.stale(before, state.seen, state.executed, partial)
        stale_lines = format_stale_baseline(stale, shown)
        if stale_lines:
            lines += ["queryguard: stale baseline entries", *stale_lines]
        return lines

    def get_resultclass(self) -> Any:
        base = super().get_resultclass()
        if self._queryguard_parallel or self._queryguard_wrapped:
            return base
        if base is None:
            # the result class of the test runner (test_runner), not unittest's
            base = getattr(self.test_runner, "resultclass", None)
        return _guarded(base or unittest.TextTestResult)
