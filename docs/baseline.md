# Baseline for existing findings

A project that adopts pytest-queryguard late usually has findings it cannot
fix at once. A baseline file records them, so that:

- a finding that is in the file does not fail a test and does not warn;
- every other finding behaves as usual, so new N+1 problems still fail;
- an entry that no longer matches anything is listed, so the file can be
  pruned as the code gets fixed.

The baseline applies to the pytest plugin, to Django's own test runner
(`manage.py test` with `QueryGuardRunner`, since 1.3.0, see
[Django](django.md#without-pytest-managepy-test)), and to every finding kind
(`relationship-load`, `repeated-statement`, `column-load`, `write-loop`,
`unused-eager-load`, `unused-columns`, `cartesian-load`, `missing-index`,
`queryset-len` and `sync-in-async`). `QueryLog.assert_no_nplusone()` does not read it.

## Create it

```console
pytest --queryguard-baseline=queryguard-baseline.json --queryguard-update-baseline
```

The run writes the file and does not fail on findings. Budgets
(`max_queries`, `max_db_time`, `max_statement_time`) are not findings: a test over its budget still
fails on this run and is never recorded, so fix the code or raise the budget.
Run the whole suite to create the file, and again to prune it. Commit the file.

Then turn it on in `pyproject.toml`; without this the next run fails on the same
findings again:

```toml
[tool.pytest.ini_options]
queryguard_baseline = "queryguard-baseline.json"
```

or `--queryguard-baseline=PATH` on the command line, which wins over the ini
option. The ini path is relative to pytest's rootdir, the command-line path to
the directory pytest was started from.

### Partial runs

An update run is either full or partial, and only a full run removes every
entry nothing produced any more.

A run is **full** when it collects the whole suite and keeps every test: no
arguments, or path arguments that cover every `testpaths` entry (`pytest`,
`pytest tests`, `pytest tests/`, `pytest .`), or the rootdir when `testpaths`
is not set. An `--ignore` in the ini `addopts` is part of how the suite is
defined, like `collect_ignore`, so a run with it is still full.

A run is **partial** when any of these applies:

- `-k`, `-m` or `--deselect` left a test out, including a `-m` in `addopts`;
- a plugin or a `conftest.py` hook removed tests from the collected items;
- `--lf`, `--sw` or `--pyargs` is given;
- `--ignore` or `--ignore-glob` is on the command line or in `PYTEST_ADDOPTS`;
- the arguments are node ids, or paths that leave out part of `testpaths`
  (`pytest tests/api` with `testpaths = tests`, or `pytest tests` with
  `testpaths = tests other`), or pytest runs from a subdirectory that does
  not hold the whole suite.

A partial run only replaces the entries of the tests that ran:

- a test that ran and produced a finding adds its entry;
- a test that ran and no longer produces a finding loses its entry;
- an entry whose test did not run is kept as it was.

The summary says how many entries were kept:

```
queryguard-baseline.json: 3 entries (0 added, 0 removed)
this run did not cover the whole suite: 2 entries kept because their tests did not run
```

An entry's `file` and `function` are the call site of its finding, usually
in application code (`app/orders.py`, `list_orders`). The rule above applies
only to an entry whose call site is inside a test function, which ties it to
that test. An entry for code outside a test (a helper or application module,
or an entry with no file) is kept on a partial run unless a finding of the
same identity shows up again; a full run prunes it. The same holds for a deleted or renamed
test: a partial run cannot tell it from one that did not run, so its entry is
removed on the next full run. Tests skipped before their call phase count as
not run. If the summary of your usual full run says it did not cover the whole
suite (a `-m` in `addopts`, for example), run once without that option to
prune the file.

Runs that stop early (`-x`, `--maxfail`, Ctrl-C, a crashed xdist worker),
runs with a collection error and `--collect-only` do not write the file at
all. A collection error counts also when the run goes on, with
`--continue-on-collection-errors` or under pytest-xdist: the tests of the
module that did not collect never ran, and a rewrite would drop their
entries. Fix the module, then update.

## What an entry is

An entry is the identity of a finding: kind, label, file and function.

```json
{
  "version": 1,
  "findings": [
    {
      "kind": "relationship-load",
      "label": "Order.customer",
      "file": "app/orders.py",
      "function": "list_orders"
    }
  ]
}
```

- `file` is relative to the rootdir, with forward slashes, so the file works
  on every operating system and from any directory.
- Line numbers and counts are not part of an entry. Moving the code, or
  loading more rows, keeps the finding baselined.
- A finding in another function, or with another label, is a different
  finding and is reported.
- `file` and `function` are `null` when the call site is unknown (some
  missing-index findings).
- A missing-index finding on a partitioned table names the partitioned table,
  not its partitions. A baseline recorded before that change, with a partition's
  name in the label, no longer matches: the finding is reported once under the
  table's name until the baseline is updated. Run once with
  `--queryguard-update-baseline`, or replace the partitions' entries in the
  file by one entry with the partitioned table's name in the label.
- Findings that the `queryguard_ignore` option or marker leaves out are not
  written to the baseline.
- Labels that carry SQL or a table name do not depend on the database
  (since 1.1.0). The label of a `repeated-statement` or `write-loop` entry is
  the normalized SQL without schema qualifiers (`scheduler.job_execution` is
  `job_execution`), identifier quotes (`"user"`, `` `user` ``), the driver's
  placeholder style (`%(id_1)s`, `%s`, `:id_1` and `$1` are all `?`, also
  with a PostgreSQL cast such as `::INTEGER`) and SQLAlchemy 2.0's column
  aliases (`customer.id AS customer_id` is `customer.id`, as 2.1 renders it).
  A `missing-index` label is the table without its schema. So one baseline
  matches on SQLite and PostgreSQL, with any driver, and on SQLAlchemy 2.0
  and 2.1. Other differences between databases, such as a function one of
  them renders differently, still make another label. Tables of the same
  name in different schemas share an entry in one function.
- The column list of a SELECT is left out of a label (since 1.3.0):
  `SELECT customer.id, customer.name FROM customer WHERE customer.id = ?` is
  kept as `SELECT ... FROM customer WHERE customer.id = ?`. A migration
  that adds a column to a table adds it to every statement the ORM writes
  for the table; with the list in the label, the finding then failed as new
  and its entry showed as stale. The list of a subquery's SELECT goes the
  same way, and the rest of the statement stays: the tables, the
  conditions, `DISTINCT`, `LIMIT`, and a subquery in the list itself
  (`SELECT ..., (SELECT count(*) FROM orders WHERE ...) FROM customer`). A list
  that names no column of a table (`count(*)`, `1`, `*`) cannot change with
  one and is kept. So two statements in one function that differ only in
  their columns (`select(Customer.id)` and `select(Customer.name)` with the
  same `WHERE`) share one entry, which accepts both. Other statements
  (`INSERT`, `UPDATE`, `DELETE`) keep their column lists.
- A file written before 1.1.0, with the label as the finding shows it, still
  matches: it is read into the same form. The next
  `--queryguard-update-baseline` writes the new form; entries that still
  match count as kept, not as removed and added. Until then the stale-entry
  list shows an old entry's label in the new form. pytest-queryguard 1.0
  matches the new form only where it is the same text, so record and use a
  baseline with 1.1.0 or later. The same holds for a file written before
  1.3.0, with the column lists: it matches, the next update writes each
  `SELECT` entry once in the short form (kept, not removed and added), and
  from then on 1.2 and older no longer match those entries, so use 1.3.0 or
  later everywhere the file is read.
- A list of tuples (`(a, b) IN ((?, ?), (?, ?))`) is `IN (...)` in a label and a
  negative number is `?`, not `-?` (since 1.6.0). An entry or a
  `queryguard_ignore` pattern with the older text still matches. A write behind
  a `WITH`, a `REPLACE` and a `MERGE` are a `write-loop` since 1.6.0; an entry of
  1.5.0, which has them as `repeated-statement`, does not match and is stale.
- The report, `--queryguard-json`, SARIF and the `queryguard_ignore` option
  and marker keep the label as the finding has it; only the baseline uses the
  form above.
- A finding in a list, dict or set comprehension is named after the function
  the comprehension is written in, on every supported Python (since 0.8.0;
  before 3.12 a comprehension runs in a frame of its own called `<listcomp>`).
  A baseline recorded on 3.11 therefore matches on 3.12 and later. A generator
  expression keeps its own frame, `<genexpr>`, on every version.
- The entries are sorted and the file ends with a newline, so running the
  update twice gives the same bytes and a diff shows only real changes.
- Other keys in an entry, or at the top of the file, are ignored when the
  file is read, so a baseline that a later release wrote with more keys still
  works; an update writes only the keys above. A key that looks like a
  misspelled `kind`, `label`, `file` or `function` (`fucntion`, `File`) is
  an error, since the entry would otherwise match nothing.

## Stale entries

```
=========== queryguard: stale baseline entries ===========
1 baseline entry in queryguard-baseline.json matched no finding in this run:
  relationship-load Order.items (app/orders.py, list_orders)
They are fixed, or this run did not cover them. After a full run, prune them
with --queryguard-update-baseline.
```

This is a notice and does not fail the run. After a partial run (`pytest
tests/one_file.py`, `-k`, `--lf`, `-x`, Ctrl-C, a collection error or
`--collect-only`) the list holds only entries of tests that ran, as a partial
update would replace them; an entry of a function outside the tests that ran
is not listed. A finding that a test does not report, because the test is
marked `allow_nplusone` or a `queryguard_ignore` pattern covers it, still
exists: its entry is not stale, and an update keeps it (it adds none).
The list is not shown when measurement is off, or after an internal error or
a crashed worker.

## Prune without adding

`--queryguard-update-baseline` writes what the run found: it removes fixed
entries and adds new findings. For a project whose rule is that the baseline
only shrinks, `--queryguard-prune-baseline` (since 1.4.0) does the first half:

```console
pytest --queryguard-baseline=queryguard-baseline.json --queryguard-prune-baseline
```

The run gates as usual, so a finding without an entry still fails or warns.
When the run passes, the entries that matched no finding are removed and the
others are kept as they are; no entry is added. A run that does not pass
leaves the file alone, because a test that fails may stop before the N+1 its
entry is for. So does a run with a skipped test, an `xfail` or an `xpass`
(under the Django runner: a skip, an expected failure or an unexpected
success), since such a test may not reach its N+1 either (a `skipif` for
another database, for one), and a run that was interrupted or stopped early
(`-x`, Ctrl-C, a collection error, `--collect-only`). Prune on a run where
every selected test passes. After a partial run only the
entries of tests that ran can go, as for an update. When nothing is stale,
the file is not rewritten:

```
=========== queryguard: baseline pruned ===========
queryguard-baseline.json: 11 entries (0 added, 1 removed)
```

It cannot run with `--queryguard-update-baseline`, and needs a baseline file
that exists. Under pytest-xdist the controller prunes once, from what every
worker found. `python manage.py test --queryguard-prune-baseline` does the
same under the Django runner, which treats a run as passed when unittest does.

## Keep it from growing in CI

A baseline is meant to shrink. Nothing stops a change from adding to it,
though: a new N+1 fails the run, and `--queryguard-update-baseline` makes it
pass again, with one more entry in a file that a reviewer may not read.
Since 1.3.0 a command compares the baseline of a change with the one of its
base and fails when the change added an entry:

```console
python -m pytest_queryguard.baseline_diff OLD NEW
```

OLD is the baseline of the base, NEW the one of the change. The command exits
with 0 when NEW has no entry that OLD lacks (removed entries are fixed
findings and pass), with 1 when it has, listing them, and with 2 when a file
is missing or cannot be read. Both files are read as the plugin reads them,
so labels are compared in their portable form and a file written before
1.1.0 matches the same findings as one written now. It runs no test and needs
no database.

```console
$ python -m pytest_queryguard.baseline_diff base-baseline.json queryguard-baseline.json
the baseline grew: 1 entry added (no entry removed)
  relationship-load  Order.customer
    app/orders.py in list_orders
Fix these findings instead of adding them to the baseline, or leave out one on purpose with the queryguard_ignore marker or option.
```

A finding left out with the `queryguard_ignore` marker or option is visible
where it is left out, next to the test or in the configuration; an entry
added to the baseline is not. When an entry really has to be added, the check
fails as it should, and the change is merged with that failure reviewed.

In GitHub Actions, on pull requests, the checkout is the merge of the pull
request into its base branch, and its first parent is the base branch: the
comparison is what merging adds.

```yaml
      - uses: actions/checkout@v7
        with:
          fetch-depth: 2   # the merge commit and the base branch under it
      # ... install the project and pytest-queryguard ...
      - name: The baseline does not grow
        if: github.event_name == 'pull_request'
        run: |
          base=$(git rev-parse HEAD^1)   # fails when the base is not in the clone
          if [ ! -e queryguard-baseline.json ]; then
            echo "no baseline in this change: nothing can have grown"
          elif git cat-file -e "$base:queryguard-baseline.json" 2>/dev/null; then
            git show "$base:queryguard-baseline.json" > "$RUNNER_TEMP/base-baseline.json"
            python -m pytest_queryguard.baseline_diff "$RUNNER_TEMP/base-baseline.json" queryguard-baseline.json
          fi
```

In GitLab CI, in merge request pipelines, the base is the merge base of the
merge request (`CI_MERGE_REQUEST_DIFF_BASE_SHA`), or the target branch in a
merged results pipeline, whose checkout already contains it:

```yaml
baseline-does-not-grow:
  stage: test
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
  variables:
    GIT_DEPTH: 0   # the merge base must be in the clone
  script:
    - pip install "pytest-queryguard>=1.3"   # or your project's pinned version
    - BASE="${CI_MERGE_REQUEST_TARGET_BRANCH_SHA:-$CI_MERGE_REQUEST_DIFF_BASE_SHA}"
    - git cat-file -e "$BASE^{commit}"   # fails when the base is not in the clone
    - |
      if [ ! -e queryguard-baseline.json ]; then
        echo "no baseline in this change: nothing can have grown"
      elif git cat-file -e "$BASE:queryguard-baseline.json" 2>/dev/null; then
        git show "$BASE:queryguard-baseline.json" > base-baseline.json
        python -m pytest_queryguard.baseline_diff base-baseline.json queryguard-baseline.json
      fi
```

Both skip the check when the base has no baseline yet, which is the change
that adds the first one, and when the change deleted the baseline. The image
of the GitLab job needs Python and git. Change `queryguard-baseline.json` to
your file's path in the repository. In a GitLab merge train the checkout can also
holds the merge requests ahead in the train, so an entry one of them added
counts as added by this one too. The snippets were written from the GitHub and
GitLab documentation; the GitHub step was run in a local repository, the
pipelines were not.

An entry's identity includes the file and the function (see
[What an entry is](#what-an-entry-is)), so renaming or moving a function that
has a baselined finding shows as one entry removed and one added, and fails
the check. That failure is expected: the output lists the new identity, and
the review can confirm it is the old finding under a new name.

## Errors

A missing file, invalid JSON, an unknown `version` or an entry with the wrong
shape stops pytest with a usage error that names the file and the problem.
`--queryguard-update-baseline` replaces a missing or unreadable file. It does
not write after `-x`/`--maxfail` stopped the run, after an internal error, after
a worker crashed, or after an interrupted run (a collection error, Ctrl-C, a
usage error or an internal pytest error), and says so in the summary. A
collection error counts as an interrupted run also with
`--continue-on-collection-errors`.

## pytest-xdist

Each worker reads the file and filters its own findings. The workers send the
identities they saw to the controller, which finds the stale entries and, on
an update, writes the file once. The output is the same as a serial run.
