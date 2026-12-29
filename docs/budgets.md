# Budgets and timing

Budgets fail a test that runs too many statements or spends too long in the database. They do not depend on N+1 detection and always fail, whatever `queryguard_mode` is set to.

## Query budgets with the `max_queries` marker

```python
import pytest


@pytest.mark.max_queries(3)
def test_order_page(client):
    client.get("/orders/1")


@pytest.mark.max_queries(limit=3)  # the same, with a keyword
def test_order_page_again(client):
    client.get("/orders/1")
```

The keyword is `limit`, as in the function below. Releases before 0.4 called
it `n`; since 0.8.0 `n=3` still works but emits a `QueryGuardDeprecationWarning`,
and it will be removed in 2.0 (see [Stability](stability.md#deprecation-policy)).
Write `max_queries(3)` or `max_queries(limit=3)` instead.

`@pytest.mark.queryguard_max_queries(3)` (since 0.8.0) is the same marker under
a name only this plugin reads. As with any marker, the closest one counts (the
function's over the class's or the module's); when one place has both
spellings, `queryguard_max_queries` counts. Use it when another plugin that reads `max_queries` is installed too,
see [below](#pytest-querycount-and-the-max_queries-marker).

The test fails when its body runs more SQL statements than the limit. The
failure lists every statement with the line that issued it; a run of one
statement from one line, the shape of an N+1, is one entry with its range and
count (`2-51. SELECT ...  (app/orders.py:17 in list_orders)  x50`). Budgets count
all statements, writes included, and they always fail, whatever
`queryguard_mode` is set to. If the test already fails on its own, an
exceeded budget is not reported, because the original failure wins.

## A default budget for every test

```ini
[pytest]
queryguard_max_queries = 20
```

Every test without a `max_queries` marker (and without an entry in the
budget file below) gets this budget. A test above it fails with the usual
budget report and the line
`(the limit is the queryguard_max_queries ini option, the default budget of tests without a marker)`.
Empty, the default, means no default budget.

## Budgets per route, for the requests of a test

Since 1.1.0, experimental (exempt from the
[deprecation policy](stability.md#experimental)). A test budget counts all a
test runs; a route budget counts each request on its own. Give route patterns
the most statements one request may run, and every test that sends a request
to that route is held to it, whatever else the test does:

```toml
[tool.pytest.ini_options]
queryguard_route_budgets = [
    "GET /books/{book_id}=5",
    "GET /api/*=10",
]
queryguard_route_default_budget = 20
```

In an ini file, one `PATTERN=LIMIT` per line:

```ini
[pytest]
queryguard_route_budgets =
    GET /books/{book_id}=5
    GET /api/*=10
queryguard_route_default_budget = 20
```

A pattern is `METHOD path` or `path`, the same as the
[in-app mode's `budgets`](in-app.md#fastapi-and-starlette): the path is an
`fnmatch` pattern matched against the route template and the request path,
and the first matching line wins. `queryguard_route_default_budget` is the
budget of every request no pattern matches; without it, such a request has
none.

A request over its budget fails the test, once per route, with the
statements and lines of the request that ran the most:

```text
queryguard: route budget: GET /books/{book_id} may run at most 2 statements per request, GET /books/1 ran 3
  (the limit is "GET /books/{book_id}" in queryguard_route_budgets)

  1. SELECT books.id, books.title, books.author_id FROM books WHERE books.id = ?  (app/main.py:31 in get_book)
  2. SELECT authors.id, authors.name FROM authors WHERE authors.id = ?  (app/main.py:32 in get_book)
  3. SELECT count(*) AS count_1 FROM reviews WHERE reviews.book_id = ?  (app/main.py:33 in get_book)
```

The statements of the test itself (its fixtures' data, a check after the
request) do not count for any request. Route budgets fail the test whatever
`queryguard_mode` is, as other budgets do, and are not judged in a test that
fails on its own.

The `queryguard_route_budgets` marker sets route budgets for one test (or a
class or module). Its patterns are matched before those of the ini file, and
`default=` replaces the default budget (`None` for none):

```python
@pytest.mark.queryguard_route_budgets({"GET /books/*": 3}, default=None)
def test_book_page(client):
    ...
```

What counts as a request, and its route:

| Application | Request | Route template |
|---|---|---|
| Starlette, FastAPI | the call of the application, so a streamed body and background tasks count | the matched route's path (`/books/{book_id}`); for a mounted sub-application with the mount prefix (`/v1/books/{book_id}`) |
| Litestar | the call of the application, streamed body and background tasks included | `path_template`, without parameter types (`/books/{book_id}` for `{book_id:int}`) |
| Flask | from the call of the application until the body has been read to its end or closed; cleanup callbacks (`call_on_close`) included | the Flask rule (`/books/<int:book_id>`) |
| Django | `request_started` to `request_finished`, as the [Django support](django.md) counts a request; `AsyncClient` requests too | `/` and `resolver_match.route` (`/books/<int:pk>/`) |

Any test client works, as each request is counted where the application
handles it: Starlette's and FastAPI's `TestClient`, httpx's `ASGITransport`,
Litestar's `TestClient`, Flask's `test_client()`, Django's `Client`. A
request without a route template (a 404, a Django request no URL pattern
resolved) matches by its path. The Flask test client reads a body only when
the test does (`response.data`); a body never read counts up to the end of
the test. Django ends a streamed response's request when its body is read to
the end or closed; until then, statements of the test count for it.

The plugin hooks into an application framework when a test with route
budgets starts, so the framework must be imported by then: in the test
module, a `conftest.py` or a fixture, as usual. A framework first imported
inside the test function is measured from the next test on. A Django request
that a middleware answers before URL resolution has no route or path: only
`queryguard_route_default_budget` applies to it.

Statements stored per request follow `queryguard_max_events`, as a test's do;
past it they are counted but not listed. A Django request is counted from the
statements its test stored, so in a test that ran more than
`queryguard_max_events` statements its count stops there.

## Lock today's counts: the budget file

A suite that already exists rarely has a sensible number per test. Record
the numbers it has today, commit them, and every test that starts running
more queries fails from then on:

```bash
pytest --queryguard-budgets=queryguard-budgets.json --queryguard-update-budgets
git add queryguard-budgets.json
```

```ini
[pytest]
queryguard_budgets = queryguard-budgets.json
```

```json
{
  "format": 1,
  "budgets": {
    "tests/test_orders.py::test_list": 3,
    "tests/test_orders.py::test_detail": 2
  }
}
```

- A failure says where its limit comes from:
  `(the limit is the budget of this test in queryguard-budgets.json; if the new count is right, update it with --queryguard-update-budgets)`.
- The order is: a `max_queries` marker, then the file, then
  `queryguard_max_queries`.
- A test that runs fewer queries passes. Run the update again to lower its
  number (the summary says how many entries were added, removed, raised and
  lowered), so the file only tightens unless someone raises a number on
  purpose.
- An update on part of the suite (`-k`, a path, `--lf`) keeps the entries of
  the tests that did not run; an update on the whole suite drops the entries
  of tests that no longer exist. A test that was skipped, failed, or errored
  in setup keeps its entry: a test that stopped halfway would otherwise get a
  number below what it runs when it passes. An update that stops early
  (`-x`, Ctrl-C, a collection error) does not write the file. It works the
  same with pytest-xdist.
- A test with its own `max_queries` marker has no entry: the marker is the
  budget.
- While the file is being updated neither its old numbers nor
  `queryguard_max_queries` are applied, so the update passes.
- An update replaces a file it cannot read (a merge conflict) only when it
  covers the whole suite, and says so; a partial update leaves such a file
  alone.
- The file has node ids, so a renamed or reparametrized test loses its entry
  until the next update.

## Query budgets with the `max_queries()` context manager

```python
from pytest_queryguard import max_queries


def test_checkout(service, cart):
    with max_queries(2):
        service.checkout(cart)
```

The block yields the same `QueryLog` as
[`record_queries()`](python-api.md), so the statements can be read after the block:

```python
def test_checkout_statements(service, cart):
    with max_queries(2) as log:
        service.checkout(cart)
    assert log.count == 2
    assert "INSERT" in log.queries[-1].sql
```

Only the statements inside the `with` block count. Above the limit it raises
`QueryBudgetExceeded`, a subclass of `AssertionError`. The context manager
does not depend on pytest, so it also works in a script or a benchmark. It
checks the budget only; N+1 detection is done by the plugin around the
whole test.

## Budgets in a test with the `queryguard` fixture

```python
def test_checkout(queryguard, service, cart):
    with queryguard.max_queries(2):
        service.checkout(cart)


def test_order_page(queryguard, client):
    with queryguard.num_queries(3) as log:  # exactly 3
        client.get("/orders/1")
    assert "JOIN" in log.queries[0].sql
    assert queryguard.count >= 3  # every statement of the test so far
```

Its blocks count only the statements of the test's own thread, or of its
asyncio task, and of work run in a copy of their context: statements that a
thread already running runs at the same time, such as a background worker
or a server thread, do not count (a `TestClient` request does, see below). That
makes them the equivalent of pytest-django's `django_assert_max_num_queries`
and `django_assert_num_queries`:

- `queryguard.max_queries(limit)` fails when the block runs more than
  `limit` statements.
- `queryguard.num_queries(expected)` fails unless it runs exactly
  `expected`; fewer fail too.
- Both raise `QueryBudgetExceeded` with every statement of the block and the
  line that issued it, and yield a `QueryLog` of the block (see
  [Reading the queries](python-api.md)). Blocks can be nested, each counts
  its own statements, and an exception raised in the block wins over the
  budget.
- The blocks count statements only. `log.assert_no_nplusone()` raises
  `RuntimeError` on their log; use `record_queries()` for that. A
  `Query.relationship` is filled in while the plugin measures the test, so
  not with `queryguard_mode = off`.
- Tasks created inside a block, threads started with `asyncio.to_thread()`
  or `contextvars.copy_context().run()`, and, on a free-threaded build of
  Python 3.14, every thread started inside it, run in a copy of the block's
  context and count in it until the block ends. A task or thread that was
  running before the block does not count. `AsyncSession` and
  `create_async_engine` statements count in the task that awaits them.
- `queryguard.queries` is a tuple of `Query` objects, the statements the
  test function has run so far, and `queryguard.count` their number. Unlike
  the blocks, they count every thread, as the plugin and `record_queries()`
  do, and so work with any async test runner (pytest-asyncio, anyio).
  Statements of fixtures, in their setup and teardown, are not in it, and
  reading them before the test function starts (in a fixture's setup)
  raises `RuntimeError`.

A FastAPI or Starlette `TestClient`, such as the `client` above, runs each
request in another thread but with a copy of the test's context, so the
endpoint's statements count in the block, whether the client was opened in a
fixture or in the test (checked by hand with anyio 3.7 and 4). A thread that was
already running and does not copy the context, such as a live server or a
worker pool, does not count: to count every thread in a block, use the
`max_queries()` function or the marker above. Like them, the
fixture fails whatever `queryguard_mode` is set to; with `queryguard_strict`
an N+1 inside a block raises `NPlusOneDetected` at the access first, with
the budget failure under it when the block had already gone over. After
an internal error of the plugin, a block and the fixture warn with
`QueryGuardInternalWarning` that their statements may be incomplete, and
`num_queries()` no longer fails on too few statements. In type hints the
fixture is `pytest_queryguard.QueryGuardFixture`.

## Time budgets with `max_db_time`

```python
import pytest
from pytest_queryguard import max_db_time


@pytest.mark.max_db_time(0.25)  # seconds
def test_order_page(client):
    client.get("/orders/1")


def test_checkout(service, cart):
    with max_db_time(0.1):
        service.checkout(cart)
```

The limit is the time the database and the driver took for the statements,
measured around each cursor call, so slow Python code in the test does not
count. The failure shows the total and the slowest statements with the line
that issued them. A `max_queries` failure shows the total database time and
its three slowest statements too. Like `max_queries`, the budget fails
whatever `queryguard_mode` is set to; `queryguard_time_budgets` makes it
[warn](#warn-instead-of-failing). In `record_queries()`, each `Query` has
a `duration` (seconds), and the log has `db_time` and `slowest(n)`.
`@pytest.mark.queryguard_max_db_time(0.25)` (since 0.8.0) is the same marker
under the plugin's own prefix, chosen the same way as `queryguard_max_queries`.

### Warn instead of failing

Query counts are the same on every run; the time depends on the machine. When a
limit that holds on your laptop fails on a loaded CI runner, let the time only
warn there and keep `max_queries` as the hard limit (since 1.6.0):

```bash
pytest -o queryguard_time_budgets=warn
```

or for every run:

```toml
[tool.pytest.ini_options]
queryguard_time_budgets = "warn"  # fail (default), warn or off
```

It applies to `max_db_time` and `max_statement_time`, as markers and as context
managers. A test over its limit passes, with a `QueryGuardWarning` that has the
same text as the failure. `off` does not judge the time at all. In a test that
fails for another finding or budget, the failure shows the time too.

## A time budget per statement with `max_statement_time`

`max_db_time` limits the total; `max_statement_time` fails when
any one statement takes longer than the limit, the way a "slow query" alert
in production would:

```python
import pytest
from pytest_queryguard import max_statement_time


@pytest.mark.max_statement_time(0.5)  # seconds, for each statement
def test_report(client):
    client.get("/reports/monthly")


def test_search(service):
    with max_statement_time(0.2):
        service.search("shoes")
```

The time of a statement is its `Query.duration`: wall time around the cursor
call, as for `max_db_time`. It grows on a loaded machine or a busy CI runner
and with the first connection to the database, so set the limit well above
the usual time of the slowest statement (several times it), to catch a
statement that got much slower rather than noise. The failure lists the
statements over the limit, slowest first (at most ten), with the line that
issued them. A statement that raised has no duration and is not judged. The
context manager judges the durations fixed when the block ends, like
`db_time`, so a statement still running in another thread then is not judged
either; the marker, like `max_db_time`, judges at the end of the test what
has finished by then. Past
`queryguard_max_events` the slowest time still counts, but the statement may
not be listed. The marker fails whatever `queryguard_mode` is set to;
`@pytest.mark.queryguard_max_statement_time(0.5)` is the same marker under the
plugin's own prefix. Like `max_db_time`, it has no ini option for a default
limit and no `QUERYGUARD` setting for the Django test runner, and the
in-application mode does not apply it.

## pytest-querycount and the `max_queries` marker

[pytest-querycount](https://github.com/ldavidsm/pytest-querycount) registers a
`max_queries` marker of its own. With both plugins installed (checked with
pytest-querycount 0.4.0), each reads every `max_queries` marker:

- `@pytest.mark.max_queries(3)` is enforced twice, by each plugin with its own
  count. When pytest-querycount fails the test first, its failure is the one
  shown, since the original failure wins (see above).
- `@pytest.mark.max_queries(limit=3)` stops the whole run at collection:
  pytest-querycount takes only a positional limit or `n=` and reports
  `@pytest.mark.max_queries needs a number`.
- `pytest --querycount-write-budgets` writes `max_queries` markers into your
  test files, and pytest-queryguard then enforces them too.

`max_db_time`, `max_statement_time` and the other markers of pytest-queryguard do not clash. To keep
the budgets of the two plugins apart, use the prefixed markers for
pytest-queryguard, which pytest-querycount does not read:

```python
@pytest.mark.queryguard_max_queries(3)  # pytest-queryguard only
@pytest.mark.max_queries(5)  # pytest-querycount (and nothing else)
def test_order_page(client):
    client.get("/orders/1")
```

With both markers on a test, pytest-queryguard uses `queryguard_max_queries`
and ignores `max_queries`. While pytest-querycount is installed,
`max_queries(n=3)`, its own spelling, does not emit the deprecation warning of
`n=`. Or turn one plugin off for a run with
`-p no:querycount` or `-p no:queryguard`.

