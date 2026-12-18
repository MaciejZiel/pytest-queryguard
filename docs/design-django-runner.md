# Design note: Django's own test runner (experimental)

Status: implemented as `pytest_queryguard.django`, experimental like the
rest of the Django support.

## Why

Most Django projects with N+1 issues that we looked at run their tests with
`manage.py test` (unittest `TestCase`s and Django's `DiscoverRunner`), not
pytest: 6 of 7 in the outreach research, some with a written rule not to
switch to pytest. The detection itself (the Django hooks in
`django_backend.py`, the collector, the detectors, the messages) does not need
pytest; only the per-test wiring in `plugin.py` does.

## Shape

- **`QueryGuardRunner`**, a `DiscoverRunner` subclass, set with
  `TEST_RUNNER = "pytest_queryguard.django.QueryGuardRunner"`. It measures
  every test. A project with a runner of its own subclasses it instead of
  `DiscoverRunner`.
- **`QueryGuardTestCase`**, a mixin for selective use under any runner:
  `class BookTests(QueryGuardTestCase, TestCase)`. Under pytest the plugin
  already measures each test, and the mixin does nothing.

No decorator: a test that must not be checked uses `ignore()` blocks or the
`ignore` patterns, as under pytest.

## The building block

Not the in-application mode (`pytest_queryguard.app`): its `Tracker` is a
per-request unit for SQLAlchemy's listeners, with sampling, budgets per route
and reporters, and its own repeat scopes. A test is what the plugin measures:
a `QueryCollector` pushed on the collector stack (`collector.push`), which
the Django hooks feed once `backends.install()` has run; then `detect()`,
`make_findings()` and `format_findings()`, as `plugin._findings` and
`plugin._analyse` do. The runner repeats those few steps (test-code split,
ignore patterns, `fail_on`, truncation note) rather than importing
`plugin.py`, which imports pytest and is tied to `pytest.Config`.

## Where a test starts and ends

unittest runs, inside `TestCase.run()`: `result.startTest()`, `setUp()`, the
test method, `tearDown()`, the cleanups (`doCleanups()`), the success or
failure report, then `result.stopTest()`. Django's `_pre_setup()` and
`_post_teardown()` (fixtures, transaction, flush) run outside `run()`, and
`django_backend` records nothing inside them anyway.

- The measurement starts in `startTest()` (the runner's result class) or at
  the start of `run()` (the mixin), and registers a cleanup first, so that it
  runs last: after `tearDown()` and the test's own cleanups.
- The cleanup pops the collector and analyses it. A failure raised there is
  reported by unittest as the test's failure (`addFailure`, before
  `addSuccess` would have been called), with the report as the message.
  `__unittest = True` in the module keeps its frames out of the traceback, as
  `pytest.fail(pytrace=False)` does in the plugin.
- `stopTest()` (or the end of the mixin's `run()`) ends a measurement whose
  cleanups never ran (a skipped test), drops the collector (the suite keeps
  every test case object until the end of the run), and shows the warnings.
- Since 1.4.0 `setUp()`, `tearDown()`, `asyncSetUp()`, `asyncTearDown()`
  and `doCleanups()` of the test case run with the collector off the stack
  (`unittest_setup.SetUpPause`, shared with the plugin; `collector.suspend()`
  keeps the start of the measurement) and the queryset-len check noting no
  new evaluation, while reads still count: they are wrapped
  as attributes of the instance when the measurement starts, and unwrapped
  when it ends. The analysing cleanup runs inside the paused
  `doCleanups()`; it ends the pause, so nothing is pushed again after it.

This measures what the plugin measures for a unittest test case under
pytest: the test method. `setUp()`, `tearDown()` and the cleanups
(`QUERYGUARD["measure_unittest_setup"] = True` measures them too, as up to
1.3), `setUpClass()` and `setUpTestData()` are not measured, like pytest
fixtures. The same suite gives the same findings under either runner.

A test that failed, errored, was skipped or failed as expected is not
analysed, as under pytest, where the test's own failure is reported alone.
`_outcome.success` cannot tell inside the cleanup: unittest sets it back to
true for each cleanup. The cleanup reads the result instead, whose last
failure, error or skip names the test (or a subtest of it) on Python 3.11
and later (in a `--parallel` worker, whose result keeps no lists, its events
since the test started), and the outcome's `errors` and `skipped` on 3.10,
which hands them to the result only after the cleanups. A result class
that records neither (an `addFailure()` that does not call unittest's) leaves
such a test analysed as before. A failure in setUp(), in tearDown()
or in an earlier cleanup counts too.

## Warnings

In warn mode each report is a `QueryGuardWarning` at the test method's
`def` line. It is issued inside the cleanup under
`warnings.catch_warnings(record=True)`: an "error" filter
(`-W "error:queryguard:UserWarning"`) raises it there, which fails the test
as `filterwarnings = error` does under pytest; "ignore" drops it. The recorded warnings are shown from `stopTest()`,
after `--buffer` has restored stderr, so they are not swallowed with the
passing test's output.

## Settings

`settings.QUERYGUARD`, a dict with the ini options' names without the
`queryguard_` prefix: `mode`, `relationship_threshold`, `repeat_threshold`,
`small_repeat_threshold`, `column_load_threshold`, `write_loop_threshold`,
`scope`, `test_code`, `fail_on`, `ignore`, `max_events`, `stack_depth`,
`baseline` and `json` (since 1.3.0), with the plugin's defaults and checks.
`json` is the one key that is no ini option: pytest has only
`--queryguard-json`. An unknown
name is an error, so a typo or an option that needs pytest (SARIF,
budget files, strict mode, index check) does not pass silently.
`--queryguard-mode` on the command line wins over the settings;
`--queryguard-update-baseline` is a command-line option only, as under
pytest, so that no settings file turns it on for everyone.
`--queryguard-json` wins over `QUERYGUARD["json"]`, as `--queryguard-mode`
over `mode`: the flag is pytest's, so a CI job passes the same one to
either runner, and the setting writes the report on every run, which
changes no outcome. `pytest.ini` and `pyproject.toml` are not read:
one project may run both runners with different settings.

Bad settings raise `ImproperlyConfigured` when the runner is created, before
any test database exists.

## Test code

The test-code classification (`callsite.TestCode`) gets the files of the
modules of the test cases in the suite, as the plugin gets the collected test
modules; the rest is unchanged (`tests/` and `test/` folders below the
working directory, which is the root, factories, `conftest.py`). Doctests'
modules are not added.

## Baseline (since 1.3.0)

The file, its identities (`baseline.key`) and its matching are the plugin's
(`baseline.load`, `baseline.split`, `baseline.write`), so one file works
under both runners. The plugin's session-level parts are shared, not copied:
`baseline.updated()` (which entries an update writes, and which a partial run
keeps), `baseline.stale()` and the summary texts in `messages.py`. Paths are
relative to the current directory, the runner's root for findings; pytest's
are relative to the rootdir, the same directory in the usual layout.

Each test records the identities of its findings after the ignore patterns
(baselined or not) and its `(file, method)`, as the plugin's `seen` and
`executed`; the baselined findings are then dropped, or all of them during an
update. `run_suite()` lists the stale entries or writes the file after the
suite ran, before the test databases are destroyed. The run is partial with
test labels other than the default `.`, a `--pattern` other than
`test*.py`, `--tag`, `--exclude-tag` or `-k`; a test counts as run when its
cleanups ran (not when unittest skipped it before `setUp()`);
an update refuses to write after `--failfast` stopped the run
(`result.shouldStop`), after an internal error, or when the loader put a
`_FailedTest` in the suite (a module that did not import, like the plugin's
collection error).

## JSON report (since 1.3.0)

The entries and the document are the plugin's (`testjson.record_counts`,
`record_findings`, `document`, `write`), at the same points: the counts when
the measurement stops (a test that failed too), the findings after the
ignore patterns and the test-code split, before the baseline drops any.
`run_suite()` writes the file after the suite, and in a `finally` when the
suite raised (Ctrl-C), then marked incomplete. `complete` is false after
`result.shouldStop` (`--failfast`), a `_FailedTest` in the suite, an
internal error, or a worker that could not send its entries.

**Test ids.** The file is keyed by test id, and `compare` matches tests by
it, so the runner uses the node id pytest gives the same test:
`path/test_x.py::Class::method`, the module's file relative to the current
directory with `/`, then the class's `__qualname__` split at the dots. A
project can then compare a `manage.py test` run with a pytest run, or switch
runners, without every test showing as removed and added. pytest's ids are
relative to its rootdir, the current directory in the usual layout, as for
the baseline. When there is no such file (a module outside the current
directory or without a file, a doctest, a class defined in a function,
whose `__qualname__` holds `<locals>`), the id is unittest's `test.id()`;
the loader's `_FailedTest` has no entry, as a collection error has none
under pytest. A class imported into another test module is not matched:
Django's `reorder_tests()` drops the second copy (`TestCase` equality is the
class and the method), so the runner has one entry, under the defining
module, where pytest has one per module that collects it. `tests/django_project/test_runner.py` runs one test file under
both and checks that the two documents are equal but the database times.

Which tests have an entry follows pytest's call phase, which runs
`TestCase.run()`: a test skipped by its decorator gets an entry (no
statements), a test of a skipped class does not (pytest skips it before the
call), and the subtests of a test are one entry, measured together. The
runner sees a decorator's skip as a measurement whose cleanups never ran,
and tells the class's skip by `__unittest_skip__` on the class.

## `--parallel`

Django runs each subsuite in a worker with `RemoteTestRunner` and its
`RemoteTestResult`, and replays the events in the main process. The runner
sets `parallel_test_suite` to a subclass whose `runner_class` measures with a
`RemoteTestResult` subclass; the main process does not measure the replay.
Each worker reads the settings and installs the hooks on its first test.
With `spawn` or `forkserver` the command-line options go to the workers
through Django's `process_setup` hook. Failures travel back as ordinary
`AssertionError`s; warnings are shown by the worker on its stderr.

With a baseline, each worker loads the file and filters its own findings.
After each subsuite, `QueryGuardRemoteTestRunner` appends one more event to
the ones Django pickles back: the identities the subsuite saw, the tests that
ran, their entries of the JSON report and whether measurement failed in the
worker. The suite's
`handle_event()` takes that event before Django's replay (which would look
it up as a result method) and merges it into the main process, which then
lists the stale entries or writes the baseline and the JSON report once,
as for a serial run (the report sorts the tests, so the order the workers
finish in does not show). A run
whose pool Django terminated (`--failfast`) leaves `result.shouldStop` set,
so a partial set of findings is never written.

## Not in this first version

Budgets per test (the `max_queries()` context manager works, as
anywhere), SARIF, the summary at the end of the run, strict mode and
the index check. Each needs a session-level part (merging the workers'
results, writing files) that the pytest plugin has; the runner has one for
the baseline and the JSON report since 1.3.0, which the others can extend.
