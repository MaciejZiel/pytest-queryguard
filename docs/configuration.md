# Configuration reference

| Option | Values | Default | Meaning |
|---|---|---|---|
| `queryguard_mode` | `fail`, `warn`, `off` | `fail` | `fail` fails a test with N+1. `warn` reports it as a `QueryGuardWarning` and lets the test pass. `off` turns detection off; tests without a budget are not measured. |
| `queryguard_relationship_threshold` | integer ≥ 2 | `2` | Number of different parent objects, loaded by one query line, for which one relationship must be lazy-loaded to count as N+1 (see [relationship-load](how-detection-works.md#relationship-load)). |
| `queryguard_repeat_threshold` | integer ≥ 2 | `5` | Number of times one normalized `SELECT` must run to count as N+1. Schema reflection (`PRAGMA`, `sqlite_master`, `pg_catalog`, `information_schema`) is not counted, see [how detection works](how-detection-works.md#repeated-statement). |
| `queryguard_small_repeat_threshold` | `0` or integer ≥ 2, below the repeat threshold | `0` (off) | Number of runs of one statement from one source line, each with different parameters, that count as N+1 although they are below `queryguard_repeat_threshold`. Pagination and writes are not counted. |
| `queryguard_scope` | `test`, `session` | `test` | Since 0.8.0 (before: `queryguard_repeat_scope`, see below). What the repeat, relationship, column-load and write-loop rules count together. `test` adds up everything one test runs, except calls on separate lines (see [Calls on separate lines](how-detection-works.md#calls-on-separate-lines)). `session` counts each database session on its own: for SQLAlchemy, each `Session` (or, for a connection no `Session` opened, each connection checkout), which is what a test that calls the application several times, each time with a `Session` of its own, needs (the requests of a test client are counted on their own without it). See [Tests with several sessions or requests](several-sessions.md). |
| `queryguard_write_loop_threshold` | `0` or integer ≥ 2 | `0` (off) | Number of single-row `INSERT`, `UPDATE` or `DELETE` statements of one shape from one source line that count as a write loop (kind `write-loop`). |
| `queryguard_strict` | bool | `false` | Raise `NPlusOneDetected` at the lazy load that makes an N+1, with the test's traceback, instead of reporting it when the test ends. See [A test failed](when-a-test-fails.md#strict-mode-fail-at-the-access). |
| `queryguard_show_patch` | bool | `false` | Since 0.8.0. Experimental (exempt from the [deprecation policy](stability.md#experimental)). Prints a patch under each `relationship-load` finding whose parent query line is certain: the loader option added to its `select()` or `query()` call, with the import. See [A patch for the parent query](when-a-test-fails.md#a-patch-for-the-parent-query). |
| `queryguard_test_code` | `off`, `warn`, `fail` | `off` | Since 0.10.0. What the N+1 findings of the test code do: findings whose statements all ran in test modules, `conftest.py`, factories (factory_boy, polyfactory) or files below a `tests` or `test` directory, with no frame of the application on the stack (test tools such as factory_boy, model_bakery or Faker may lie between). `off` leaves them out and counts them in a section of the terminal summary that says how to see them, `warn` reports them as a `QueryGuardWarning`, `fail` reports them like the application's (as 0.9.0 and earlier did). See [Test code](how-detection-works.md#test-code). |
| `queryguard_fixtures` | `off`, `warn`, `fail` | `off` | Since 1.5.0. What the N+1 findings in the setup of a fixture do. `warn` and `fail` check each fixture of your project on its own, from its start to its `return` or `yield`, and report at the first test that used it, with the fixture's name. Rows the fixture seeds in its own code are test code and are not reported; an installed plugin's fixtures are not checked. `setUp()`, `setUpClass()`, `setup_method()` and the other set-up methods are checked the same way. See [Fixtures](how-detection-works.md#fixtures). |
| `queryguard_measure_unittest_setup` | `true`, `false` | `false` | Since 1.5.0. Measures `setUp()`, `tearDown()`, `asyncSetUp()`, `asyncTearDown()` and the cleanups of a unittest test case together with its test method, as 1.4 and earlier did. By default only the test method is measured, as the fixtures of a pytest test are not; `setUpClass()` and Django's `setUpTestData()` are never measured with the test. To check the set-up apart, use `queryguard_fixtures`. See [What is measured](how-detection-works.md#what-is-measured). For `manage.py test`: `measure_unittest_setup` in `QUERYGUARD`. |
| `queryguard_sync_in_async` | `off`, `warn`, `fail` | `off` | Experimental. Reports SQLAlchemy statements of a sync `Session` or `Engine` that run inside a running asyncio event loop and block it (kind `sync-in-async`, see [How detection works](how-detection-works.md#sync-in-async)); `warn` only warns, `fail` fails the test in `fail` mode. |
| `queryguard_cartesian_load` | `off`, `warn`, `fail` | `warn` | Reports a SELECT that joins two collections side by side, whose rows grow as their product (kind `cartesian-load`, see [How detection works](how-detection-works.md#cartesian-load)); `warn` only warns, `fail` fails the test in `fail` mode. |
| `queryguard_unused_eager_load` | `off`, `warn`, `fail` | `off` | Experimental (exempt from the [deprecation policy](stability.md#experimental)). Reports relationships a test eager-loads and never reads (kind `unused-eager-load`); `warn` only warns, `fail` fails the test in `fail` mode. See [docs/unused-eager-load.md](unused-eager-load.md). |
| `queryguard_unused_columns` | `off`, `warn`, `fail` | `off` | Experimental (exempt from the [deprecation policy](stability.md#experimental)). Reports a class whose rows a query loads with at least 8 columns when the test reads at most half of them, and suggests `load_only()` (kind `unused-columns`); `warn` only warns, `fail` fails the test in `fail` mode. See [docs/unused-columns.md](unused-columns.md). |
| `queryguard_queryset_len` | `off`, `warn`, `fail` | `off` | Experimental (exempt from the [deprecation policy](stability.md#experimental)). Django only. Reports a queryset that `len()` or `bool()` (`if qs:`, `not qs`) in the application loads in full when its rows are never read, and suggests `.count()` or `.exists()` (kind `queryset-len`); `warn` only warns, `fail` fails the test in `fail` mode. See [Django](django.md#queryset-len-experimental). |
| `queryguard_empty_growth` | `off`, `warn`, `fail` | `warn` | Since 1.3.0. What [`assert_queries_do_not_grow()`](recipes-query-count-scaling.md#when-no-statement-runs) does when no SQL statement ran at any size (a mock, a cache, a connection the plugin does not see) and the call passes no `allow_empty`: `warn` issues a `QueryGuardWarning`, `fail` raises `QueryBudgetExceeded`, `off` passes. `allow_empty=True` or `False` on a call wins over it. |
| `queryguard_time_budgets` | `off`, `warn`, `fail` | `fail` | Since 1.6.0. What [`max_db_time`](budgets.md#time-budgets-with-max_db_time) and [`max_statement_time`](budgets.md#a-time-budget-per-statement-with-max_statement_time), as markers and as context managers, do when the time is over the limit: `fail` fails the test, `warn` issues a `QueryGuardWarning`, `off` does not judge them. Whatever `queryguard_mode` is; `max_queries` is not affected. |
| `queryguard_fail_on` | kinds or `fnmatch` patterns, one per line | empty (no limit) | The finding kinds that fail a test in `fail` mode; the other kinds are reported as `QueryGuardWarning` and the test passes. For example `relationship-load` alone. Empty: every kind fails, except `cartesian-load`, `sync-in-async`, `unused-eager-load`, `unused-columns` and `queryset-len`, which fail only when their own option is `fail` (by default `cartesian-load` warns and the other four are off). A kind fails when `queryguard_mode` is `fail`, its own option (if it has one) is `fail`, and `queryguard_fail_on` is empty or matches it. Budgets always fail. |
| `queryguard_column_load_threshold` | integer ≥ 2 | `5` | Number of different instances of one class that must load deferred or expired columns on their own to count as N+1. |
| `queryguard_max_events` | integer ≥ 0 | `10000` | Statements (and relationship loads) stored per test for reports. Beyond it they are only counted, and the report says so. `0` stores everything. |
| `queryguard_stack_depth` | integer ≥ 0 | `3` | Lines of your code shown under `first at` as `called from`, innermost first: the callers that led to the finding, with SQLAlchemy, pytest and plugin frames left out. Also in the SARIF file (as a code flow) and the JSON file (`stack`). `0` shows none. Also how deep a `stack=` ignore pattern looks. |
| `queryguard_ignore` | patterns, one per line | empty | Findings to leave out of reports: `KIND LABEL [file=GLOB] [function=GLOB] [stack=GLOB]`, see [Opting out](ignoring.md); `stack` matches any frame of the reported stack, as deep as `queryguard_stack_depth`, see [Matching the call stack](ignoring.md#matching-the-call-stack). |
| `queryguard_baseline` | path | empty | Baseline file, relative to the rootdir: findings listed in it do not fail or warn, see [Baseline](baseline.md). |
| `queryguard_budgets` | path | empty | Budget file, relative to the rootdir: each test listed in it fails above its number of queries, see [Budgets](budgets.md#lock-todays-counts-the-budget-file). |
| `queryguard_max_queries` | integer | empty | Default query budget of every test without a `max_queries` (or `queryguard_max_queries`) marker or an entry in the budget file. |
| `queryguard_route_budgets` | `PATTERN=LIMIT`, one per line | empty | Since 1.1.0, experimental (exempt from the [deprecation policy](stability.md#experimental)). The most SQL statements one request of a route may run, for every request a test sends to a Starlette, FastAPI, Litestar, Flask or Django application: `GET /books/{id}=5`. The pattern is `METHOD path` or `path`, an `fnmatch` pattern matched against the route template and the request path; the first matching line wins. See [Budgets per route](budgets.md#budgets-per-route-for-the-requests-of-a-test). |
| `queryguard_route_default_budget` | integer ≥ 0 | empty | Since 1.1.0, experimental. The statement budget of every request that no `queryguard_route_budgets` pattern matches. |
| `queryguard_index_check` | `true`, `false` | `false` | Checks each `SELECT` for a missing index (PostgreSQL 16 or newer, and `SELECT`, `UPDATE` and `DELETE` on SQLite, MySQL and MariaDB). |
| `queryguard_index_advisor` | `true`, `false` | `true` | Suggests an index for each missing-index finding, see [Index advisor](index-advisor.md). Used with the index check. |
| `queryguard_hypopg` | `auto`, `on`, `off` | `auto` | Verifies the suggested indexes with the hypopg extension: `auto` when it is installed, `on` also creates it inside the check's savepoint, `off` never uses it. |
| `queryguard_index_ignore_tables` | table names or `fnmatch` patterns, one per line | empty | Tables the index check ignores. A pattern matches `table` or `schema.table`, quoted or not, for example `countries`, `"UserAccount"`, `lookup_*` or `audit.*`; the spellings are the same as in the `queryguard_ignore` option and marker, see [Ignoring findings](ignoring.md). |

Any invalid value stops pytest with a usage error.

The options with a fixed set of values (`queryguard_mode`, `queryguard_scope`, `queryguard_test_code`, `queryguard_fixtures`, `queryguard_unused_eager_load`, `queryguard_unused_columns`, `queryguard_queryset_len`, `queryguard_cartesian_load`, `queryguard_sync_in_async`, `queryguard_empty_growth`, `queryguard_time_budgets`, `queryguard_hypopg`) and `--queryguard-mode` ignore case and surrounding spaces: `WARN`, `Warn` and `warn` mean the same.

In `pyproject.toml`:

```toml
[tool.pytest.ini_options]
queryguard_mode = "warn"
queryguard_relationship_threshold = 3
queryguard_repeat_threshold = 10
queryguard_index_check = true
queryguard_index_ignore_tables = ["countries", "lookup_*"]
```

With pytest 9 you can use the native TOML table instead:

```toml
[tool.pytest]
queryguard_mode = "warn"
queryguard_relationship_threshold = 3
queryguard_repeat_threshold = 10
queryguard_index_check = true
queryguard_index_ignore_tables = ["countries", "lookup_*"]
```

`pytest.ini` and `setup.cfg` work as usual.

### Deprecated names

| Old name | Use instead | Since | Removed in |
|---|---|---|---|
| `queryguard_repeat_scope` (ini option) | `queryguard_scope` | 0.8.0 | 2.0 |
| `repeat_scope=` of `QueryLog.assert_no_nplusone()` and `pytest_queryguard.app.Settings` | `scope=` | 0.8.0 | 2.0 |
| `max_queries(n=...)` (marker keyword) | `max_queries(limit)` or `max_queries(limit=...)` | 0.8.0 | 2.0 |

The old names keep working and emit a `QueryGuardDeprecationWarning` that
names the replacement: an ini option once per run, a keyword at each place
that uses it. Setting `queryguard_scope` and `queryguard_repeat_scope` (or
`scope=` and `repeat_scope=`) to different values is an error. See the
[deprecation policy](stability.md#deprecation-policy).

The warning classes, `pytest_queryguard.QueryGuardWarning` for N+1 and
missing indexes in `warn` mode (and for an `assert_queries_do_not_grow()`
that recorded no statement, see `queryguard_empty_growth`, and for a time
budget with `queryguard_time_budgets = warn`),
`pytest_queryguard.QueryGuardInternalWarning` for an internal error and
`pytest_queryguard.QueryGuardDeprecationWarning` for an option or name that a
later release may remove (a `DeprecationWarning`, not a `QueryGuardWarning`),
work with pytest's usual warning filters. For example, to turn the findings
of `warn` mode back into failures for one job:

```toml
[tool.pytest.ini_options]
queryguard_mode = "warn"
filterwarnings = ["error::pytest_queryguard.QueryGuardWarning"]
```

A blanket `filterwarnings = error` has the same effect: in `warn` mode it makes
every finding fail its test, like `fail` mode. The failure shows the finding,
prefixed `QueryGuardWarning:`, without a traceback (not the plugin's source and
not another plugin's hook wrapper), and ends with a hint: to keep warn mode's
findings as warnings under such a filter, add
`-W default::pytest_queryguard.QueryGuardWarning`.

An "error" filter never applies to `QueryGuardInternalWarning`: a bug in the
plugin must not fail a test, so with `-W error` or `filterwarnings = error`
that warning is still shown in the warnings summary, not raised. An "ignore"
filter hides it as usual; the "queryguard: measurement stopped" section of the
summary is printed either way.

Command-line options:

| Option | Meaning |
|---|---|
| `--queryguard-mode=fail\|warn\|off` | Overrides `queryguard_mode` for this run. |
| `--queryguard-report` | Prints the 10 tests with the most queries at the end of the session (tests with equal counts by node id), then up to 10 places where one statement ran with different parameters, too few times to be reported: what `queryguard_small_repeat_threshold = 2` would report. |
| `--queryguard-baseline=PATH` | Baseline file for this run; overrides `queryguard_baseline`. |
| `--queryguard-sarif=PATH` | Writes the findings of this run to `PATH` as SARIF 2.1.0. |
| `--queryguard-codequality=PATH` | Since 1.3.0. Writes the findings of this run to `PATH` as a GitLab Code Quality report. See [CI](ci.md#gitlab-code-quality). |
| `--queryguard-json=PATH` | Writes each test's statement counts (total and by verb), database time and findings to `PATH` as JSON, to compare runs. See [CI](ci.md#query-counts-as-json). |
| `--queryguard-update-baseline` | Writes the findings of this run to the baseline file instead of reporting them. |
| `--queryguard-prune-baseline` | Removes the baseline entries that no longer occur and adds none; the run gates as usual and the file changes only when it passes. |
| `--queryguard-strict` | Turns `queryguard_strict` on for this run. |
| `--no-queryguard-strict` | Turns strict mode off for this run, whatever `queryguard_strict` says. |
| `--queryguard-show-patch` | Since 0.8.0, experimental. Turns `queryguard_show_patch` on for this run. |
| `--no-queryguard-show-patch` | Turns `queryguard_show_patch` off for this run. |
| `--queryguard-write-patch=PATH` | Since 0.8.0, experimental. Writes the patches of this run's findings to `PATH` as one file for `git apply`, from the rootdir; an empty file when there is none. See [A patch for the parent query](when-a-test-fails.md#a-patch-for-the-parent-query). |
| `--queryguard-budgets=PATH` | Budget file for this run; overrides `queryguard_budgets`. |
| `--queryguard-update-budgets` | Writes each test's query count of this run to the budget file. |
| `--queryguard-index-check` | Turns the missing-index check on for this run. |
| `--no-queryguard-index-check` | Turns the missing-index check off for this run, whatever `queryguard_index_check` says. |

Of a flag and its `--no-` form, the last one on the command line wins.


## Markers

| Marker | Meaning |
|---|---|
| `max_queries(limit)` | Fails the test if it runs more than `limit` SQL statements. See [Budgets and timing](budgets.md). |
| `max_db_time(seconds)` | Fails the test if its statements take more than that many seconds in total. |
| `max_statement_time(seconds)`, `queryguard_max_statement_time(seconds)` | Fails the test if any one of its statements takes more than that many seconds (wall time; use a generous limit). The `queryguard_` spelling wins as for `queryguard_max_db_time`. See [Budgets and timing](budgets.md#a-time-budget-per-statement-with-max_statement_time). |
| `queryguard_max_queries(limit)`, `queryguard_max_db_time(seconds)` | Since 0.8.0. The same as `max_queries` and `max_db_time`, under names no other plugin reads; the closest marker counts, and when one place (function, class, module) has both spellings, the `queryguard_` one. Use them when [pytest-querycount](budgets.md#pytest-querycount-and-the-max_queries-marker) is installed too. |
| `queryguard_route_budgets(budgets, default=...)` | Since 1.1.0, experimental. Route budgets for the requests of this test, as a mapping `{"GET /books/{id}": 5}`, matched before the `queryguard_route_budgets` option's; `default=` replaces `queryguard_route_default_budget` (`None`: no default). See [Budgets per route](budgets.md#budgets-per-route-for-the-requests-of-a-test). |
| `queryguard_ignore(*labels, kind=..., file=..., function=..., stack=...)` | Since 0.8.0. Leaves out findings: all of them without arguments, or only those that match the `fnmatch` patterns, like the `queryguard_ignore` option. See [Ignoring findings](ignoring.md). |
| `allow_nplusone(*labels, kind=..., file=..., function=..., stack=...)` | The name of `queryguard_ignore` before 0.8.0; a permanent alias, it does not warn. |
| `allow_missing_index(*tables)` | Skips the missing-index check for the test, or only for the given tables. `queryguard_ignore` without arguments does not affect the index check; with patterns it also matches missing-index findings, as in `queryguard_ignore("public.audit_log", kind="missing-index")`. |

## Fixture

| Fixture | Meaning |
|---|---|
| `queryguard` | `queryguard.max_queries(limit)` and `queryguard.num_queries(expected)` blocks that count the statements of the test's own thread or task, and `queryguard.queries`, the statements of the test function. See [Budgets and timing](budgets.md#budgets-in-a-test-with-the-queryguard-fixture). |
