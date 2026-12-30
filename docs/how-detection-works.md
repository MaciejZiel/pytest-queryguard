# How detection works

pytest-queryguard does not read your code. It listens to the SQL that
SQLAlchemy sends while a test function runs, and applies a few rules to what
it saw.

## What is measured

1. When pytest starts (unless `queryguard_mode = off`; budgets still install
   the listeners when a test needs them), the plugin adds class-level
   SQLAlchemy listeners: `before_cursor_execute` and `after_cursor_execute`
   on `Engine` see every SQL statement and time it, and tell a relationship
   lazy load or a column load from the ORM's options on its `SELECT`;
   `after_begin` and `after_flush` on `Session` note which `Session` a
   connection serves and what a flush wrote; the `load` and `refresh`
   instance events note which query loaded each object (see below).
2. Measurement covers only the test function body, so queries in fixture
   setup and teardown are not counted: rows seeded there would be reported in
   most suites. When a fixture calls the code under test itself (it makes the
   request, the tests check the response), wrap that call in
   [`record_queries()`](python-api.md) and call `log.assert_no_nplusone()`
   after the block, or turn on the check of [fixtures](#fixtures). Nor are
   those of a unittest test case's `setUp()`,
   `tearDown()` and cleanups (`asyncSetUp()` and `asyncTearDown()` too), which
   unittest runs inside the test call: since 1.5.0 only the test method is
   measured, and `queryguard_measure_unittest_setup = true` measures them as
   before.
3. Each statement is stored with its call site: the first stack frame outside
   SQLAlchemy, pytest, the standard library, `site-packages` and the plugin
   itself. For async sessions the search continues in the parent greenlets,
   where the awaiting code runs. The methods of a `Session` or `AsyncSession`
   subclass (SQLModel's `exec()`, an application's override of `execute()`)
   are passed over too: they are part of the session, and the line that
   called the session is the call site. Only when no other frame of the
   application is on the stack is the session method the call site.
4. After the test, the stored events are checked against the budget and the
   rules below. A test stores at most `queryguard_max_events` statements;
   past that they are only counted, and the report says so. A test that
   already failed on its own is not checked: its failure is reported alone
   (see [Limitations](limitations.md) for strict mode, which still records
   the N+1 it raised).

The findings are then filtered by the `queryguard_ignore` option, the
`queryguard_ignore` marker and the [baseline](baseline.md), and reported as a
failure, a `QueryGuardWarning` or a line in the [SARIF file](sarif.md),
depending on `queryguard_mode` and `queryguard_fail_on`. The N+1s of the test
code itself are left out by default (see [Test code](#test-code)).

## The rules

Every rule produces a finding with a kind, a label, a call site and a hint.

In short, the kinds and what they do by default:

| Kind | Reports | Default |
|---|---|---|
| [`relationship-load`](#relationship-load) | one relationship lazy-loaded for 2 or more parents | fails |
| [`repeated-statement`](#repeated-statement) | one SELECT shape run 5 or more times | fails |
| [`column-load`](#column-load) | 5 or more objects of one class reloading columns (deferred, expired, subclass) | fails |
| [`cartesian-load`](#cartesian-load) | one SELECT that joins two collections side by side | warns (`queryguard_cartesian_load`) |
| [`write-loop`](#write-loop) | one INSERT, UPDATE or DELETE per row | off (`queryguard_write_loop_threshold`) |
| [`sync-in-async`](#sync-in-async) | a sync Session's statement run inside a running event loop | off (`queryguard_sync_in_async`; in the application `sync_in_async`), experimental |
| [`missing-index`](#missing-index) | a SELECT no index can serve | off (`--queryguard-index-check`) |
| [`unused-eager-load`](#unused-eager-load-experimental) | an eager-loaded relationship the test never reads | off, experimental |
| [`unused-columns`](#unused-columns-experimental) | wide rows of which the test reads few columns | off, experimental |
| [`queryset-len`](#queryset-len-experimental) | a Django queryset loaded by `len()` or `bool()` whose rows are never read | off, experimental |

"Fails" is in the default `queryguard_mode = fail`; in `warn` mode every kind
only warns, and [budgets](budgets.md) fail either way.

### relationship-load

One relationship (for example `Order.customer`) is lazy-loaded for at least
`queryguard_relationship_threshold` (default 2) different parent objects
that one query line loaded (see "Where the parents were loaded" below).
The label is the relationship. The hint is `joinedload` for a many-to-one or
one-to-one relationship and `selectinload` for a collection; [Fix it](when-a-test-fails.md#3-fix-it)
shows where it goes and its import. The rule counts
distinct parent objects, not statements, so it is independent of how
SQLAlchemy batches the loads.

The parents are grouped by the line of the query that loaded them, as strict
mode groups them: a loop over the rows of one query is an N+1, two
single-object lookups that each read the relationship
(`session.get(Order, 1).customer`, then `session.get(Order, 2).customer`) are
not. Lookups made one by one at the same line (`for id in ids:
get_order(id).customer`) count together. With Django, the parents of one query line
are also told apart by the lines that called the read: a helper that gets one
object and reads its relationship, called once from each of two lines, is two
lookups, while the same helper called in a loop is an N+1. The finding counts the lazy loads of
the groups that reach the threshold; when several do, it names the first
query line and how many others. When the query of a parent is unknown
(objects the test created that a query or `session.get()` handed back without
reading their row, objects loaded before the test body, objects that two
queries read), the plugin cannot tell which query it belongs to: such parents
are grouped by the line that read the relationship instead. A loop reads it at
one line; code that creates three objects and reads each one's relationship on
a line of its own (SQLModel's tutorials) is no N+1. A parent of unknown origin
also counts for every query line's group whose parents were read at the same
line, so an unknown origin never hides a loop. A query line
whose lazy loads all ran inside an `ignore("relationship-load")` block is
left out of the finding, the other lines are still reported.

The grouping has a cost: a loop over the rows of several queries that return
one row each (`for order in [*open_orders, *closed_orders]` with one order of
each) has a single parent per query line and is not reported; give the test
two rows for one of the queries, as for any N+1 test.

When two or more `relationship-load` findings of a test have their parents
from the same single query line, the report puts a note above them with that
line and their total: usually one loop over its rows reads `order.event`,
`order.customer` and `order.event.organizer`. Each can have a small count in
a test with two rows; together they are what that query costs, and one
change to it fixes them all. A finding whose parents came from more than one
line is left out of the note. The note gives no cost per row: a count is of
the loads that ran, and the identity map and parents shared by several rows
make those fewer than the rows.

#### Refreshing an object with an eager relationship

`session.refresh(obj)`, `session.refresh(obj, ["children"])` and the reload of
an expired object do not run a mapped `lazy="selectin"` or `lazy="subquery"`
loader the way a query does. SQLAlchemy loads such a collection for that one
object through its immediate loader, with the parent attached, which is also
how a lazy load looks. The plugin tells the two apart: while the loader runs
for a refresh (the outer load has a refresh state), the statement keeps the
relationship label but is not counted as a lazy load, because
`selectinload` is already the mapped strategy. Only the loader's own query is
exempt: its parent must be the refreshed object and its relationship the one
the loader loads. An `immediateload()` option on a plain query, every
`lazy="select"` access, and a lazy load that user code runs while the loader
builds the children (a `@reconstructor` or a `load` event reading a
`lazy="select"` relationship) are still lazy loads.

A loop of refreshes is its own finding, a column-load (see below), not a
relationship-load: `for obj in objs: session.refresh(obj)` is reported once the
column-load threshold (default 5) is reached, and the collection queries it
runs are never a repeated-statement finding. A refresh that reads back the
object the flush before it wrote is not counted at all (see "Refresh after a
write" under column-load).

The plugin tells the immediate loader's statement by the outer query's
context, which SQLAlchemy hands to it (the private execution option
`sa_top_level_orm_context`, the same from 2.0.13 to 2.1): for a refresh it
names the object refreshed. If a SQLAlchemy release stops passing it, these
loads count as lazy loads again, as before this rule: a possible false
positive, never a missed lazy load and never an error.

#### Where the parents were loaded

The report names the query that loaded the parent objects
(`parents loaded at`) and chains the loader hint from it. The call site of
each `SELECT` is kept with its result, and while the ORM turns its rows into
objects the `load` instance event (and `refresh`, for an object the `Session`
already had whose row the query reads again) stores that call site and the
object's load path (`Order -> Order.customer -> Customer`) on the object's
state. The call site is looked up once per query, not per row. Objects of a
`selectinload` or `subqueryload` query and of a lazy load inherit the site of
the query they were loaded for. A lazy load later reads them from its parent,
and the finding uses them only when all its loads agree: a single site (or,
when the parents of several query lines each reach the threshold, the first
one and how many others), and a single load path that can be written as
`select(Root).options(loader(A.b).loader(B.c))` (no aliased class or
`of_type()`). Otherwise the line is left out and the hint names the
relationship's own class, as without the information. An object whose row
two queries from different places read gets no origin; one that a query
returns from the identity map without reading its row fires no event, so it
keeps the query that loaded it. Origins are kept per measurement: an object
loaded before the test body (or before a `record_queries()` block) has none
there. A block that starts or ends, in the test or in another thread, does
not take the test's origins away. The in-app mode does not record origins
and prints the earlier hint.

#### How a lazy load's statement is attributed

The ORM keeps what a `SELECT` is for in the options of that execution: the
parent object of a lazy load, the object of a column load and the
relationship path of a loader. The plugin reads them in
`before_cursor_execute`, from the statement itself, so nothing else that runs
in between can take or clear them: the autoflush before a lazy load, the
`Session`'s begin step (the engine's `begin` event and `after_begin`
listeners, such as SQLAlchemy's pysqlite `BEGIN` recipe), statements of
another `Session` on the same connection (a second `Session` joined to the
external connection of a "test in a transaction" fixture), and other asyncio
tasks or threads. A lazy load that never reaches the database (a
`do_orm_execute` listener of yours answers it from a cache) is not counted.
These options are private to SQLAlchemy; the plugin reads them in one place
and is tested from SQLAlchemy 2.0.13 to 2.1.

### repeated-statement

One `SELECT` runs at least `queryguard_repeat_threshold` (default 5) times in
one test. Statements are compared after normalization: whitespace is
collapsed, literals and parameter placeholders become `?`, and `IN (...)`
lists of any length are one shape, also lists of tuples (`(a, b) IN ((?, ?),
(?, ?))`, a composite key). Statements already reported as a
relationship or column load are not counted again, and `INSERT`, `UPDATE`
and `DELETE` are never counted by this rule (nor `REPLACE`, `MERGE` and a write
behind a `WITH`, as `WITH c AS (...) UPDATE ...`), nor are transaction-control
statements: `BEGIN`, `COMMIT`, `ROLLBACK` (also `ROLLBACK TO SAVEPOINT`),
`SAVEPOINT`, `RELEASE`, `START TRANSACTION` and `SET TRANSACTION`. A loop that
commits on each pass runs one `BEGIN` and one `COMMIT` per pass, for example
with SQLAlchemy's pysqlite `BEGIN` recipe, and that is not a query to batch.
`CREATE`, `ALTER` and `DROP` are not counted either: migrations that a test
runs make the same index or table more than once.
Budgets (`max_queries`) still count these statements. Other `SET` statements
(`SET search_path`, `SET LOCAL ...`) are counted like any statement, and so is
a `BEGIN` that opens a block rather than a transaction (`BEGIN
load_order(:id); END;`). A loop that opens a `SAVEPOINT` for each row still
shows its `INSERT`s to the [write-loop](#write-loop) rule. Pagination and
chunked `IN` loads are not counted either, when their parameters show it (see
below). The label is the normalized statement. This rule sees Core and
`text()` statements as well as ORM ones.

The fix it prints depends on the statement. A plain `SELECT` per item is
fetched with `WHERE id IN (...)` (Django: `in_bulk(ids)`). Since 1.2.0, a
statement whose first column is `COUNT`, `SUM`, `AVG`, `MIN` or `MAX`, also
inside `COALESCE`, `CAST` or `ROUND`
(`obj.children.count()` or `session.scalar(select(func.count())...)` per item)
is computed for every item in one grouped query instead: `GROUP BY` the column
it filters on, a `column_property`, or Django's `annotate(n=Count(...))`
(`from django.db.models import Count`).
The same aggregate over the whole table (no `WHERE`, the same parameters each
time) is run once before the loop.
A query for the first rows of one key (`WHERE user_id = ? ORDER BY day DESC
LIMIT 1`) is replaced by one that numbers the rows of every key (`row_number()`),
unless the models show that the column is unique. When no model has the column
(raw SQL on an unmapped table) the fix is written in SQL, with the names of the
statement; it is right for a unique key too. A `LIMIT` without an `ORDER BY` on
another column takes any row of the key, so it gets `WHERE user_id IN (...)`
without the `LIMIT`. With more conditions (`WHERE user_id = ? AND status = ?`) the
key is the column whose value differs between the runs, when that is the only
difference, and the fix says to keep the others. When two values differ, or the
parameters cannot be read, the general text stays.
A query with `GROUP BY` on another column than the key (`WHERE user_id = ? GROUP BY
status`) needs the key in the `SELECT` list and the `GROUP BY` too. With a
second condition or `GROUP BY 1` the general text stays.

Schema reflection is not counted either, by this rule or by the small-repeat
rule: SQLAlchemy's `MetaData.reflect()`, `Inspector.has_table()` and
`metadata.create_all()` run one catalog query per table, and Alembic's
autogenerate and version-table checks do the same, so a loop over them is no
N+1 the application could batch. A statement is skipped when it starts with
`PRAGMA`, `SHOW`, `DESCRIBE` or `DESC` (MySQL and MariaDB), reads `sqlite_master`, `sqlite_schema`, `sqlite_temp_master` or
`sqlite_temp_schema` (also as `main.` or `temp.`), or reads anything in the
`pg_catalog` or `information_schema` schema. It is matched on the normalized
text, so a string value such as `'sqlite_master'` does not count, nor does a
name in an SQL comment, or a CTE or table alias the statement itself names
`sqlite_master`, `pg_catalog` or `information_schema`. A statement that joins
an application table with a real catalog is skipped too.
Not skipped: PostgreSQL catalog tables read without the schema name (`pg_class` found through the search path). These
statements still count for `max_queries` and appear in the report.

A `SELECT` that reads no table and takes no value is not counted by either
rule: `SELECT 1`, `SELECT CURRENT_TIMESTAMP`, `SELECT now()`,
`SELECT version()`, `SELECT 1 FROM DUAL`. A test or a wait loop repeats it to
check a connection or a clock, and it does not depend on an item. Only
literals and a short list of functions that return the same kind of answer on
every call qualify (`now()`, `version()`, `current_database()`,
`CURRENT_TIMESTAMP`, `CURRENT_USER` and similar), and only when no run had bound
parameters. Everything else is still counted, among it a sequence or an id
read once per row (`nextval('seq')`, `seq.NEXTVAL`, `NEXT VALUE FOR seq`,
`LAST_INSERT_ID()`, `lastval()`, `SCOPE_IDENTITY()`, `@@IDENTITY`), a `WHERE`,
any `FROM` other than `DUAL` alone, and SQLAlchemy's `select(literal(1))`,
which sends the value as a parameter. Budgets still count every probe.

With `queryguard_small_repeat_threshold` set (off by default, for example
`2`), a statement that ran at least that many times but fewer than the repeat
threshold is reported too, if all of these hold: every run came from the same
source line, every run had different parameters, the statement is not a write,
transaction control or a schema change, and it is not pagination (`OFFSET`, or `LIMIT` with a `>` or `<` condition on
a parameter) or a chunked `IN` load as described below.

#### Pagination and chunks

Walking through a result page by page, and loading a long list of keys in
slices, run one statement shape many times on purpose. Both rules leave such
runs alone when the statements and their bound parameters show it. Each
parameter is classified by the SQL just before it: after `OFFSET` it is the
offset, after `LIMIT` (or `FETCH FIRST`, `TOP`) the page size, after `<`,
`<=`, `>` or `>=` a range bound, inside an `IN (...)` list a list member, and
anything else a plain value. Literal `LIMIT 4 OFFSET 8` values count as page
size and offset. The values come from the parameters the driver got, by
position (`?`, `%s`, `$1`) or by name (`%(name)s`, `:name`).

The runs of one shape are **pagination** when all of these hold:

- the statement has `OFFSET`, or `LIMIT` with a range bound;
- the plain values, the `IN` lists and the page size are the same in every run:
  only the cursor (the offsets and range bounds) changes. A loop over items
  changes a plain value (`WHERE customer_id = ?`), so the first page of each
  customer's orders is still reported;
- the page size, when it is known, is more than one row. `LIMIT 1 OFFSET n`
  reads a table one row per statement and is still reported, which answers the
  concern in [#60](https://github.com/MaciejZiel/pytest-queryguard/issues/60);
- the cursor moves the same way (up or down) from run to run and never repeats,
  and an offset moves by at least the page size, so pages do not overlap;
- a keyset bound is an integer and moves by at least the page size: the next
  cursor is the last key of a full page (only the step after the last, partly
  filled page may be shorter, and it ends the walk). A loop that passes each row's own key
  (`WHERE id > :row_id LIMIT 3` for every row) moves it by one row and is
  reported. String and date bounds cannot be measured, so their walks are
  reported as before;
- the walk may start again from its first cursor once (a test that reads the
  same list twice). The same walk run three or more times is a loop-invariant
  query inside a loop and is reported, and so is a restart anywhere else.

The runs are a **chunked `IN` load** when all of these hold:

- one `IN` list changes from run to run and everything else is the same. When
  several change (`sender IN (...) OR receiver IN (...)`), each of them has to
  meet the next two conditions;
- the lists share no value: together they partition one list of keys;
- every list has the same length, at least 50 values, except one shorter list
  (the remainder, in any position). In a list of tuples each tuple is one
  value. PostgreSQL's `id = ANY(...)` with an array parameter (a Python list or
  tuple) is read the same way, in a statement without a `NOT`.

The minimum of 50 is there because per-item lists are short: the two
addresses of an order, a customer's ten orders. A helper called with each
customer's own orders sends equal-sized lists that share no value, which only
their length tells apart from chunks. Batch sizes of loaders and ORMs are
larger (`selectinload` uses 500). A list of one id per run is reported.

What these rules cannot see, and so still report: a polling loop and a
loop-invariant query, which both repeat one statement with the same
parameters (the first is fine, the second is a bug, and the statements are the
same); composite keyset conditions such as `a < ? OR (a = ? AND b < ?)`, where
the bound is also a plain value; keyset walks on a string or date column; `IN`
lists written as literals; and two chunked loads of the same keys in one test
(the lists overlap). A parameter that cannot be read (an unknown placeholder
style, values that do not compare) means the statements are reported as
before.

### column-load

At least `queryguard_column_load_threshold` (default 5) instances of one class
each go back to the database for columns they already have a row for. The
report tells these causes apart: a deferred column (`deferred()`, `defer()`,
`load_only()`), where the hint is `undefer(Model.column)`; whole instances
expired by `commit()`, `expire(obj)` or `expire_all()`, where the hint is
`expire_on_commit=False` (a `refresh()` in a loop gets its own hint); some
columns marked expired while the rest of the instance is loaded, where the
label says `deferred or expired` because SQLAlchemy marks the two cases the
same way: a `session.expire(obj, ["name"])`, or a query whose rows did not
have the columns (`from_statement()` with fewer columns, an entity aliased to
a subquery of some of them), and the hint names both fixes (a column that the
database sets in each `UPDATE`, `onupdate=func.now()`, is expired by the flush,
and the hint is `eager_defaults`); and the columns of a subclass that a query of
its base class left out (joined- or single-table inheritance: `select(Employee)` does
not select `Engineer.language`), where the hint is `selectin_polymorphic` or
`polymorphic_load="selectin"` for a table of their own, and `with_polymorphic`
or `polymorphic_load="inline"` for single-table inheritance. SQLAlchemy marks
those subclass columns as expired, so the plugin tells them from an `expire()`
by the class each instance was loaded as: a base class of it that maps none of
the columns. The hint names that class. A `session.expire(obj, [...])` of
subclass columns of an object loaded through a base-class query gets the
subclass hint too. The label is the class and its deferred columns
(`Book.summary`) or the class and the cause (`Book (expired)`,
`Book (deferred or expired)`, `Book (refresh)`, `Engineer (polymorphic)`). `session.refresh(obj, ["name"])` is a refresh too, although
it expires the names before loading them.

#### Refresh after a write

A repository layer often refreshes every object it creates or updates, to read
server defaults and `onupdate` values (advanced-alchemy's `auto_refresh`, on
by default, does it after each `add()` and `update()`). Each of those
refreshes is asked for once per write, so a test that creates ten rows through
such a repository is not a loop of reads. A `session.refresh()` of an object
that the latest flush of its Session inserted, or changed (a column or a
collection, after a net change), is therefore not counted, for one object per
class and flush; its statement still carries the column-load label, so it is
not a repeated statement either. A loop that writes one object, flushes and
refreshes it in each iteration is therefore not a column-load finding; its
INSERT or UPDATE statements are what the opt-in [write-loop](#write-loop)
rule reports. Still counted:

- a refresh of an object that was only read (`for obj in query: session.refresh(obj)`);
- refreshing every row of one bulk insert (`add_all()`, one flush, a refresh
  per row): the first refresh is let through, the others count;
- a second refresh of the same write, and a refresh of an object an older
  flush wrote;
- a refresh of an object that was in `session.dirty` but had no net change
  (an attribute set to its own value), since the flush wrote nothing for it;
- attributes reloaded after `commit()` or `expire()` without a refresh (the
  `expired` cause).

### write-loop

Off by default. With `queryguard_write_loop_threshold` set (for example `5`),
the same `INSERT`, `UPDATE` or `DELETE` shape, one row per statement, run that
many times from one source line is reported, with a hint to write the rows
together (`session.add_all()` and one flush, or
`session.execute(insert(Model), rows)`). `executemany` and statements that
carry several rows are already batched and never counted: a multi-row `VALUES`,
and the statements of Django's `bulk_create()` and `bulk_update()`. Neither are
the chunks of one list of keys (`DELETE ... WHERE id IN (...)` with 50 or more
keys each, by the rules of [Pagination and chunks](#pagination-and-chunks)).
`REPLACE`, `MERGE` and a write behind a `WITH` count as writes too. The statements of one ORM
flush count as one: on a dialect without `insertmanyvalues`, `session.add_all()`
and one `flush()` still send one `INSERT` per row, and that is not a loop in
your code. A `flush()` or `commit()` per row, which is, is reported. The flush
is recognized from the call stack (SQLAlchemy's `Session._flush`); if a future
SQLAlchemy release changes that, such a flush is reported again until the
detection is updated.

### What the count rules count together

The relationship, repeated-statement, column-load and write-loop rules count
over a scope. By default (`queryguard_scope = test`) the scope is the
whole test, except that a `Session` (or connection checkout) begun from
application lines that no other `Session` of the test began from is counted on
its own: a store method that opens a `Session` per call, called on separate
lines, is not a loop. Each request that the test sends through a test client
to a Starlette, FastAPI, Litestar, Flask or Django application is counted on
its own too: the repetition across requests is no N+1, an N+1 inside one
request is. With `session`, each SQLAlchemy `Session`, or each connection
checkout for statements no `Session` ran, is counted on its own (in each
request), and a finding needs one scope to reach the threshold. See [Tests
with several sessions or requests](several-sessions.md#sessions-begun-on-separate-lines).

#### Calls on separate lines

Within a scope, the rules also tell a loop from calls on separate lines. Each
statement is stored with its call path: the line of every frame of your code
on the stack, up to the test function (a recursive function counts at its
innermost frame, so every depth of a recursion has the same path). The passes
of a loop run a statement from the same path; code that calls the same helper
on six lines of its own, or a test that sends six requests one after the
other through one shared `Session`, runs it from six paths. So:

- a statement whose call path no other run of it has is counted on its own,
  and never reaches a threshold alone;
- the runs whose path repeats count together, whatever path each has, so a
  loop whose passes take two paths (an `if`/`else` in the loop body) is not
  split in two;
- so do the runs whose paths part at one line that calls different
  functions directly: a loop whose passes each call a method of their own
  (five items of five classes, a handler looked up in a dict per item) calls
  them all from the line of the loop. Paths that part at different lines of
  one function are calls on separate lines, and so are a request hook and a
  view that a framework calls for one request: the framework's frames lie
  between the test line and each of them.

A function that counts six statuses with one helper, one call per line, runs
a fixed number of queries whatever the data: no repeated-statement finding.
The same lookup in a loop is reported as before. A loop shorter than the
threshold next to calls on separate lines is not reported: four passes and a
fifth run on a line of its own are four runs of the loop.

For a lazy load and a column load the path is only the lines of the test code
that called the application (see [Test code](#test-code)): a loop over objects
that are already in the `Session` lazy-loads some of them only, so a single
lazy load at a line of the application can still be a pass of a loop. Two
requests the test sends from separate lines are not: each lazy-loads the
customer of its own order, and the two loads are not an N+1. Lazy loads that
test code runs itself (no application frame) are not split. In strict mode the
lazy loads of all test lines count together, as strict mode decides at the
load, before the later loads show which lines call the application again.

Not split by call path: the statements of a test past
`queryguard_max_events`. The requests of a test client do not need it: each
is a unit of its own, whatever thread or task runs it (see
[What the count rules count together](#what-the-count-rules-count-together)).

### Fixtures

With `queryguard_fixtures = fail` (or `warn`; off by default, since 1.5.0)
the setup of each fixture is checked too:

```ini
[pytest]
queryguard_fixtures = fail
```

```text
queryguard: N+1 detected in the setup of fixture 'report'

  Order.customer was lazy-loaded 6 times
```

- Each fixture is measured on its own, from its start to its `return` or
  `yield`, so five fixtures that make one call each are not a loop. The
  teardown is not measured.
- A finding is reported at the first test that uses the fixture. For a class,
  module or session fixture that is one test, not all of them (under
  pytest-xdist, one per worker that sets it up); when that test fails on its
  own, is skipped or is marked `allow_nplusone`, the next test that uses the
  fixture reports it.
- The loops a fixture runs in its own code to seed rows are
  [test code](#test-code), left out by default, also when the fixture is in a
  plain module loaded with `pytest_plugins`: with the option on, the module of
  a fixture counts as test code. A loop in the application that
  the fixture calls is reported, also when the fixture calls it only to seed
  rows: leave it out with `ignore()` in the fixture, `queryguard_ignore` or
  the [baseline](baseline.md).
- Only the rules that find N+1s, cartesian loads and sync calls in async code
  apply. Budgets, statement counts, strict mode, the index check and the
  `unused-*` checks still cover the test function only.
- The set-up methods are checked in the same way, each under its own name
  (`N+1 detected in setUp()`): `setUp()`, `asyncSetUp()` and `setUpClass()`
  of unittest, with Django's `setUpTestData()` as part of `setUpClass()`, and
  pytest's `setup_method()`, `setup_class()`, `setup_function()` and
  `setup_module()`. With `queryguard_measure_unittest_setup = true`, `setUp()`
  and `asyncSetUp()` count with the test instead.
- Fixtures of installed packages other than your project's own are not
  checked, nor are set-up methods that your classes only inherit from such a
  package. The rows of a Django `TestCase`'s `fixtures = [...]` are loaded by
  Django, not by your code, and are left out. The option is for pytest: it does nothing under the Django test
  runner (`manage.py test`).

### Test code

A test exercises the application, and also runs code of its own: factories
that create its rows, helpers that build the expected values, a test client
that sends requests. That code never runs in production, so an N+1 in it is
not a defect of the application, and by default
(`queryguard_test_code = off`) it does not fail the test.

A file is test code when it is:

- a Python test module that pytest collected (its test functions, its
  helpers, a unittest `setUp`);
- a `conftest.py`;
- below a directory named `tests` or `test` inside pytest's rootdir
  (`tests/factories.py`, `tests/utils/client.py`). When the rootdir is
  itself such a directory (its `pytest.ini` is the configuration, or pytest
  runs from inside it with no configuration file), every file below it is
  test code, when the directory above it holds `.git`, `pyproject.toml`,
  `setup.py`, `setup.cfg` or `tox.ini` and the rootdir holds none of them
  (a repository checked out into a directory named `test` is not test
  code);
- a module that defines a [factory_boy](https://factoryboy.readthedocs.io/)
  or [polyfactory](https://polyfactory.litestar.dev/) factory class, wherever
  it lives (`myapp/testing/factories.py`).

A statement, lazy load or column load is the test code's when every frame of
your code on its stack is test code, and no installed package that may be
the application lies between the test and the statement. An installed
package may be the application when it is:

- your project installed into `site-packages` (`pip install .`, tox): a
  package or module of the same name is in pytest's rootdir or in its `src`
  folder (in the project's root and its `src` when the rootdir is its tests
  folder), or its distribution was installed from a path inside the project
  (the `direct_url.json` that pip and uv write: tox's wheel, a package of a
  monorepo under `packages/`);
- a framework that runs your project's declarations with no line of your
  code on the stack: the request handling of Django, Django REST framework,
  Starlette, FastAPI, Flask, Litestar and other web frameworks, Django
  Ninja, the admin of Django, SQLAdmin, Starlette-Admin, Flask-Admin and
  Flask-AppBuilder, and GraphQL (graphql-core, Graphene, Strawberry,
  Ariadne).

A statement such a package runs for the test stays the application's. Any
other installed package is a library that the code uses, as the ORM is: a
settings store the test reads (pretalx's settings through hierarkey), the
signal receivers of an audit log that the test's `add()` fires
(paperless-ngx's django-auditlog), a test tool (factory_boy, polyfactory,
model_bakery, mixer, django-dynamic-fixture, Faker, pytest plugins), a
`Session` subclass (SQLModel's `Session.exec()`). One frame of the
application is enough to make it the application's: a loop in the
application that a test helper calls, a request handler that a test client
in `conftest.py` calls, a model event that a factory's flush fires, a
settings form of the project that the test saves. Those are reported as
before.

The count rules then run twice: once on the application's statements and
loads, whose findings fail the test as usual, and once on those of the test
code. With `queryguard_test_code = off` the second findings are only counted,
in a section at the end of the run that names five of the tests, in node
id order:

```
============================ queryguard: test code =============================
422 N+1 findings in test code left out (299 tests): the loop is in a test module, conftest.py, a factory or a helper under tests/, not in the application.
To see them: pytest -o queryguard_test_code=warn, or set queryguard_test_code = warn (or fail) in the pytest configuration.
Why: https://maciejziel.github.io/pytest-queryguard/how-detection-works.html#test-code
  tests/test_accounts.py::test_create_account
  tests/test_accounts.py::test_delete_account
  tests/test_billing.py::test_invoice_lines
  tests/test_billing.py::test_refund
  tests/test_orders.py::test_list_orders
  and 294 more
```

`warn` reports them as a `QueryGuardWarning`, and `fail` counts the statements
of the test code with the application's, as 0.9.0 and earlier did. The ignore patterns,
markers and blocks match them in every mode, so a pattern written for them is
not stale. With `off` they are not in the SARIF file or the JSON file; a
baseline entry for one still counts as matched (it is not stale), and
`--queryguard-update-baseline` keeps it, but adds none that is not there
yet. Strict mode does not raise at a lazy load of the test code with `off`
or `warn`.

Why a factory counts as test code: a factory's lookup per object (a role
looked up by name for every user it creates) slows the suite, but it is not
in the application, and fixing it does not change what production does. The
same goes for a helper that builds the expected values with lazy loads. Where
a factory or a helper is shared with production code, or the application
lives below a `tests` directory, set `queryguard_test_code = fail`.

#### Loops of the test

A loop in the test that calls the application once per pass (a case per
pass, a page per request, an object per `create()` or factory call) makes
the application run its statements once per pass: in production each call
is a request or a job of its own. Each statement and load records the call
of the application that test code made (the frame the test's line called,
past the frames of test tools such as factory_boy's `create_batch()`).
When more than one call took part and no call ran a statement twice at one
line of the application (a lazy load: read the relationship of one object at
that line), the repetition is the test code's: it follows
`queryguard_test_code` as above, and is counted in the same section with
`off`. A call may run it on a few lines of its own: a release that reads the
talks of the new schedule and those of the previous one runs the query twice
per call, as it does for each release in production. A call that ran the
statement twice at one line is a loop (or a repetition) of the application,
and so is one whose runs part at a line that calls a method per item (see
[Calls on separate lines](#calls-on-separate-lines)): the finding stays the
application's, whatever the test around it does.

```python
def test_order_pages(session):
    for order_id in ids:                # the test's loop
        order_page(session, order_id)   # one order and its customer: test code's

def test_releases(session):
    for version in versions:
        release(session, version)       # two schedules' talks, on two lines: test code's

def test_order_lists(session):
    for customer_id in ids:
        order_list(session, customer_id)  # a lazy load per order inside: reported
```

The call is the frame that the test's line called, also when that is an
installed package that may be the application (your project installed
non-editable): a loop of the test that calls it once per pass is the test
code's too.

`fail` counts them with the application's, as 1.0 did. Strict mode decides
at the lazy load, before the later calls are known, and still raises at the
second pass.

The requests of a test client are units of their own (see
[What the count rules count together](#what-the-count-rules-count-together)):
a loop of the test over requests is neither the application's N+1 nor the
test code's repetition.

What it cannot tell apart: an application function defined in a test module
(the shortest example in a bug report) is test code; move it to a module of
its own, or set `queryguard_test_code = fail`.

### unused-eager-load (experimental)

Off by default. See [Unused eager loads](unused-eager-load.md).

### unused-columns (experimental)

Off by default. See [Unused columns](unused-columns.md).

### queryset-len (experimental)

Django only, off by default. See [Django](django.md#queryset-len-experimental).

### cartesian-load

One query, so no count rule and no budget sees it:

```python
select(Customer).options(joinedload(Customer.orders), joinedload(Customer.notes))
```

The SELECT joins both collections to the customer, so each customer comes
back once per pair of an order and a note: 20 orders and 20 notes are 400
rows for one customer, and the ORM folds them back into 20 + 20 objects. The
rows grow as the product of the collections, which is slow and memory-heavy
long before a test notices.

The rule reads the loader options of each top-level ORM SELECT, and the
loader strategies of the mapping (`relationship(lazy="joined")`, or the old
`lazy=False`) of each
entity it loads. It reports a statement in which two collections are joined
side by side:

- **side by side**: neither is on the path of the other.
  `joinedload(Customer.orders).joinedload(Order.items)` is a chain whose rows
  grow with the number of items, not a product, and is not reported;
  `joinedload(Order.customer).joinedload(Customer.notes)` with
  `joinedload(Order.items)` is (a scalar on the way does not multiply, the
  two collections still do).
- **in one statement**: a `selectinload` or `subqueryload` on the way starts
  a SELECT of its own, so `selectinload(Customer.orders).joinedload(Order.items)`
  and `...joinedload(Order.tags)` are a product inside that second SELECT and
  are reported, while `joinedload(Customer.orders)` with
  `selectinload(Customer.notes)` is not.
- a `defaultload()` or `lazyload()` step runs the relationship's own loader,
  usually a lazy load with a SELECT of its own, so
  `defaultload(Customer.orders).joinedload(Order.items)` with
  `...joinedload(Order.tags)` is a product inside each lazy load and is
  reported.
- `contains_eager()` is left out: a query that joins on purpose to filter
  chose its rows. So are wildcards (`joinedload("*")`) and a select of
  several entities whose collections belong to different entities.
- With a chain next to a collection,
  `joinedload(Customer.orders).joinedload(Order.items)` and
  `joinedload(Customer.notes)`, the product is orders x notes: the finding
  names the topmost collection of each branch.

The label names the collections, `Customer.notes + Customer.orders`; the fix
keeps one `joinedload` and turns the others into `selectinload`, one more
query each and no repeated rows:

```
  Customer.notes and Customer.orders were joined into one query side by side, once
  first at app/customers.py:12 in list_customers
    called from tests/test_customers.py:5 in test_list_customers
  kind: cartesian-load  label: Customer.notes + Customer.orders
  docs: https://maciejziel.github.io/pytest-queryguard/how-detection-works.html#cartesian-load
  each row repeats per pair of their items: the rows grow as their product
  fix: load all but one of them with selectinload, e.g.
       select(Customer).options(joinedload(Customer.notes), selectinload(Customer.orders))
       (one more query for each, and no repeated rows)
```

- A strategy of the mapping counts as SQLAlchemy uses it: where no option of
  the query names the relationship and no wildcard (`lazyload("*")`,
  `Load(A).raiseload("*")`) covers it, and below an eager step only. Two
  collections with `lazy="joined"` are reported on every `select()` of the
  class, `session.get()` included; a collection with `lazy="joined"` next to
  a `joinedload()` option is reported too. A relationship that loads lazily
  is not followed (its children are joined only if it is read), and a
  self-referential relationship is followed only as deep as its `join_depth`.
  A `select()` of columns (`select(A.id)`), `from_statement()` and a
  `Query` with `enable_eagerloads(False)` load no instances and are left out.

It warns by default (`queryguard_cartesian_load = warn`); `fail` fails the
test in `fail` mode, `off` turns the check off.

The rule does not count rows: it cannot know that two collections stay small,
such as a user's two roles and two e-mail addresses joined into one login
query, and reports them like two that grow. A test database rarely holds as
many rows as production, so a rule that counted them would miss the products
that matter. When a product stays small by design, keep the joins and silence
that one finding: `queryguard_ignore = cartesian-load User.emails + User.roles`
in the configuration, or `with ignore("cartesian-load"):` around the query (see
[Ignoring findings](ignoring.md)). A product on the mapping is fixed on the
query (`selectinload()` of all but one of the collections) or on the mapping
(`lazy="selectin"`).

### sync-in-async

Experimental (see [Stability](stability.md#experimental)), SQLAlchemy only, off by default. A sync `Session`, `Engine` or `Connection`
used inside async code runs its statement on the thread of the event loop:

```python
@app.get("/orders")
async def list_orders():
    return session.scalars(select(Order)).all()  # a sync Session
```

The endpoint works and its tests pass, but while the database answers, the
loop serves no other request. Under load, one slow query stalls every
connection of the worker.

With `queryguard_sync_in_async = warn` (or `fail`), the rule marks each
statement that runs while an asyncio event loop is running in the same
thread on an engine with a sync driver (one that is no `AsyncEngine`), when
it runs inside an `async def` of the application or inside an ASGI request
(`http` or `websocket`). It reports one finding per `async def` of the
application: the one nearest to the statements on the stack, which is the
code to change (the endpoint, middleware or `async` dependency that calls
the sync code). The label is that function's name, so
`queryguard_ignore = sync-in-async list_orders` (or the `function=` of a
marker) leaves out one endpoint. A sync helper that the endpoint calls is
in the `first at` line, with the callers of that very statement:

```
  2 statements ran on a sync Session inside a running event loop
  (blocking it: the loop serves nothing else meanwhile)
  first at app/repository.py:8 in get_one
    called from app/orders.py:12 in list_orders
  in async function list_orders (app/orders.py:12)
  kind: sync-in-async  label: list_orders
  docs: https://maciejziel.github.io/pytest-queryguard/how-detection-works.html#sync-in-async
  fix: use AsyncSession / create_async_engine, or run the sync work in a
       thread (await run_in_threadpool(...) / asyncio.to_thread(...)),
       or make the endpoint a plain def
```

With no `async def` of the application on the stack, a statement of a
request is reported under the function of the application that ran it. One
that no line of the application ran, such as a lazy load while FastAPI
serializes the `response_model` of an `async def` endpoint after it
returned, is reported under the request's endpoint (Starlette's
`scope["endpoint"]`, also FastAPI's): `in a request to list_orders
(app/orders.py:10)`, at the endpoint's first line.

Not reported:

- `AsyncSession` and `AsyncEngine`, `run_sync()` included: on an async
  driver (asyncpg, aiosqlite, ...) SQLAlchemy awaits the driver, so the loop
  goes on. A sync engine (psycopg2, sqlite3, ...) used inside `run_sync()`
  still blocks the loop and is reported.
- a statement run in another thread: `asyncio.to_thread()`,
  `run_in_threadpool()`, a plain `def` FastAPI endpoint (FastAPI runs it in
  a worker thread), code without a running loop.
- statements of an ASGI `lifespan`: a sync `create_all()` or seed in the
  application's startup or shutdown (a `lifespan` function or
  `@app.on_event("startup")`, run by `with TestClient(app)`) serves no
  request yet.
- statements of test code, and those an async test runs through a sync
  function of the application with no `async def` of the application or
  request in between (`async def test_x(): seed_rows()`): they block only
  the test's own loop.

`warn` only warns; `fail` fails the test in `fail` mode. Django is not
checked: its ORM raises `SynchronousOnlyOperation` in async code by itself.
In the [in-application mode](in-app.md#a-sync-session-in-async-code),
`sync_in_async="on"` runs the check on every request (since 1.3.0).

### missing-index

Off by default; PostgreSQL 16 and newer, SQLite, MySQL and MariaDB. See the
[PostgreSQL](index-check.md), [SQLite](index-check-sqlite.md) and
[MySQL and MariaDB](index-check-mysql.md) pages.

## Thresholds and why

| Option | Default | Why this value |
|---|---|---|
| `queryguard_relationship_threshold` | 2 | One lazy load of a relationship is normal. Two parents each loading it is the smallest case of a loop over rows, and the rule has to work on test databases with a few rows. Raise it if two is too strict for your code (see the [FAQ](faq.md)). |
| `queryguard_repeat_threshold` | 5 | A few runs of one statement are often a deliberate small batch, so the default is higher than for relationships. |
| `queryguard_small_repeat_threshold` | 0 (off) | Catches loops of two to four runs; off because it can report small legitimate repetition, so it is a choice. |
| `queryguard_column_load_threshold` | 5 | Touching a few objects after a `commit()` is ordinary test code; the limit is as high as the repeat rule's. |
| `queryguard_write_loop_threshold` | 0 (off) | Row-by-row writes are normal in many tests, so the kind is opt-in. |

The defaults are choices, not measurements. Every threshold is an ini option.

## What the rules cannot see

See [Limitations](limitations.md). In short: only SQLAlchemy statements are
seen, only inside the test body, and a rule says that a pattern happened, not
that production would be slow.
