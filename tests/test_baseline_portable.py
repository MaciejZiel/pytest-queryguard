"""Baseline labels that do not depend on the database or the SQLAlchemy series.

A ``repeated-statement`` or ``write-loop`` label is SQL as the driver got it, and
a ``missing-index`` label may name a schema; the baseline keeps them without
schema qualifiers, quotes, placeholder style and SQLAlchemy 2.0's column
aliases, and still reads a file written in the full form before 1.1.0.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pytest_queryguard import baseline
from pytest_queryguard.baseline import portable, portable_sql, portable_table
from pytest_queryguard.detectors import normalize
from pytest_queryguard.findings import Finding
from pytest_queryguard.ignores import label_matches

pytestmark = pytest.mark.allow_nplusone

MODELS = (Path(__file__).parent / "models.py").read_text()
OLD_FILE = (
    Path(__file__).parent
    / "fixtures"
    / "baseline"
    / ("v1-postgresql-sqlalchemy-2.0.json")
)

SQLITE_21 = "SELECT customers.id, customers.name FROM customers WHERE customers.id = ?"
# what the baseline keeps of it: the select list changes when a column is added
PORTABLE = "SELECT ... FROM customers WHERE customers.id = ?"


@pytest.mark.parametrize(
    "sql",
    [
        SQLITE_21,
        # SQLAlchemy 2.0 labels each ORM column
        (
            "SELECT customers.id AS customers_id, customers.name AS customers_name "
            "FROM customers WHERE customers.id = ?"
        ),
        # psycopg, pg8000 / MySQL drivers, asyncpg, oracledb
        (
            "SELECT customers.id, customers.name FROM customers "
            "WHERE customers.id = %(id_1)s"
        ),
        "SELECT customers.id, customers.name FROM customers WHERE customers.id = %s",
        "SELECT customers.id, customers.name FROM customers WHERE customers.id = $1",
        "SELECT customers.id, customers.name FROM customers WHERE customers.id = :id_1",
        # a PostgreSQL cast on the parameter
        (
            "SELECT customers.id, customers.name FROM customers "
            "WHERE customers.id = %(id_1)s::INTEGER"
        ),
        # a schema (Table(schema=...) or schema_translate_map), with 2.0 aliases
        (
            "SELECT shop.customers.id AS shop_customers_id, shop.customers.name AS "
            "shop_customers_name FROM shop.customers WHERE shop.customers.id = %(id_1)s"
        ),
        # quoted names: standard and MySQL
        (
            'SELECT "shop"."customers"."id", "shop"."customers"."name" FROM '
            '"shop"."customers" WHERE "shop"."customers"."id" = %s'
        ),
        (
            "SELECT `customers`.`id`, `customers`.`name` FROM `shop`.`customers` "
            "WHERE `customers`.`id` = %s"
        ),
    ],
)
def test_one_statement_has_one_label_everywhere(sql: str) -> None:
    assert baseline._portable_names(sql) == SQLITE_21
    assert portable_sql(sql) == PORTABLE


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (
            (
                "INSERT INTO shop.orders (customer_id) VALUES (%(customer_id)s) "
                "RETURNING shop.orders.id"
            ),
            "INSERT INTO orders (customer_id) VALUES (?) RETURNING orders.id",
        ),
        (
            "UPDATE shop.orders SET note=%(note)s WHERE shop.orders.id = %(id_1)s",
            "UPDATE orders SET note=? WHERE orders.id = ?",
        ),
        (
            "DELETE FROM `shop`.`orders` WHERE `orders`.`id` = %s",
            "DELETE FROM orders WHERE orders.id = ?",
        ),
        # a list of tuples, which labels spelled out up to 1.5.0
        (
            "SELECT count(*) FROM t WHERE (t.a, t.b) IN (VALUES (?, ?), (?, ?))",
            "SELECT count(*) FROM t WHERE (t.a, t.b) IN (...)",
        ),
        (
            (
                "SELECT count(*) FROM t WHERE (t.a, t.b) IN "
                "((%(p_1)s::INTEGER, %(p_2)s::VARCHAR(?)))"
            ),
            "SELECT count(*) FROM t WHERE (t.a, t.b) IN (...)",
        ),
        # a negative literal, whose minus labels kept up to 1.5.0
        (
            "SELECT count(*) FROM t WHERE t.a = -? AND t.b - ? > -?",
            "SELECT count(*) FROM t WHERE t.a = ? AND t.b - ? > ?",
        ),
        # a schema named like a table: only the qualifier goes
        ("SELECT auth.auth.id FROM auth.auth", "SELECT auth.id FROM auth"),
        # a FROM list: the schema is known from the first table
        (
            "SELECT a.x FROM s.a, s.b WHERE s.b.y = ?",
            "SELECT a.x FROM a, b WHERE b.y = ?",
        ),
        # aliases the code wrote are kept apart from 2.0's column labels
        (
            (
                "SELECT count(*) AS n FROM orders JOIN customers AS customers_1 "
                "ON customers_1.id = orders.customer_id LIMIT ? OFFSET ?"
            ),
            (
                "SELECT count(*) AS n FROM orders JOIN customers AS customers_1 "
                "ON customers_1.id = orders.customer_id LIMIT ? OFFSET ?"
            ),
        ),
        # FROM in IS DISTINCT FROM and in a function is not before a table
        (
            "SELECT o.x FROM orders AS o WHERE o.a IS DISTINCT FROM o.b",
            "SELECT o.x FROM orders AS o WHERE o.a IS DISTINCT FROM o.b",
        ),
        (
            "SELECT EXTRACT(year FROM orders.created) FROM shop.orders",
            "SELECT EXTRACT(year FROM orders.created) FROM orders",
        ),
        # but a subquery's FROM is
        (
            "SELECT anon_1.id FROM (SELECT c.id FROM shop.c) AS anon_1",
            "SELECT anon_1.id FROM (SELECT c.id FROM c) AS anon_1",
        ),
        # an alias named like the schema keeps its columns
        ("SELECT s.x FROM s.t AS s", "SELECT s.x FROM t AS s"),
        # 2.0 reads a subquery's columns by their labels, 2.1 by their names
        (
            (
                "SELECT anon_1.customers_id FROM (SELECT customers.id AS customers_id "
                "FROM customers) AS anon_1"
            ),
            "SELECT anon_1.id FROM (SELECT customers.id FROM customers) AS anon_1",
        ),
        # only SQLAlchemy's labels go, not CAST(... AS type) or the code's own
        (
            "SELECT CAST(orders.total AS NUMERIC), orders.total AS revenue FROM orders",
            "SELECT CAST(orders.total AS NUMERIC), orders.total AS revenue FROM orders",
        ),
        # casts of more than one word
        (
            (
                "SELECT a.ts FROM a WHERE a.ts = $1::TIMESTAMP WITHOUT TIME ZONE "
                "AND a.n = %(n)s::NUMERIC(?, ?) AND a.d = %(d)s::DOUBLE PRECISION"
            ),
            "SELECT a.ts FROM a WHERE a.ts = ? AND a.n = ? AND a.d = ?",
        ),
        # a quoted name that is not a plain name keeps its quotes
        ('SELECT "a""b".x, "c d".y FROM t', 'SELECT "a""b".x, "c d".y FROM t'),
        # a function in a schema is not a table
        (
            "SELECT pg_catalog.lower(name) FROM t",
            "SELECT pg_catalog.lower(name) FROM t",
        ),
    ],
)
def test_portable_names(sql: str, expected: str) -> None:
    assert baseline._portable_names(sql) == expected
    assert baseline._portable_names(expected) == expected  # again changes nothing
    # the select list goes after the names: the result is the same either way
    portable = portable_sql(sql)
    assert portable == portable_sql(expected)
    assert portable_sql(portable) == portable


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("orders", "orders"),
        ("shop.orders", "orders"),
        ('"shop"."Orders"', "Orders"),
        ('"we.ird"', "we.ird"),
        ('shop."user"', "user"),
    ],
)
def test_portable_table(label: str, expected: str) -> None:
    assert portable_table(label) == expected


def test_only_sql_and_table_labels_change() -> None:
    lazy = ("relationship-load", "Order.customer", "a.py", "f")
    assert portable(lazy) == lazy
    assert portable(("missing-index", "shop.orders", None, None)) == (
        "missing-index",
        "orders",
        None,
        None,
    )
    assert portable(("write-loop", "INSERT INTO s.t (a) VALUES (%s)", "a", "f"))[1] == (
        "INSERT INTO t (a) VALUES (?)"
    )


def test_a_file_written_before_1_1_reads_into_the_portable_form() -> None:
    identities = baseline.load(OLD_FILE)
    assert identities == {
        ("missing-index", "customers", "test_a.py", "test_repeat"),
        ("relationship-load", "Order.customer", "test_a.py", "test_loop"),
        ("repeated-statement", PORTABLE, "test_a.py", "test_repeat"),
        (
            "write-loop",
            "INSERT INTO customers (id, name) VALUES (?, ?)",
            "test_a.py",
            "test_writes",
        ),
    }


def test_dumps_writes_the_portable_form() -> None:
    old = ("repeated-statement", OLD_LABEL, "test_a.py", "test_repeat")
    entries = json.loads(baseline.dumps([old]))["findings"]
    assert entries == [
        {
            "kind": "repeated-statement",
            "label": PORTABLE,
            "file": "test_a.py",
            "function": "test_repeat",
        }
    ]


OLD_LABEL = json.loads(OLD_FILE.read_text())["findings"][2]["label"]

REPEAT = """
from sqlalchemy import select
from qgmodels import Customer, Order, make_sync_session


def test_repeat():
    session = make_sync_session()
    for customer_id in (1, 2, 3, 1, 2):
        session.execute(select(Customer).where(Customer.id == customer_id)).all()


def test_loop():
    session = make_sync_session()
    for order in session.query(Order).all():
        _ = order.customer.name
"""


@pytest.fixture
def project(pytester: pytest.Pytester) -> pytest.Pytester:
    pytester.makepyfile(qgmodels=MODELS, test_a=REPEAT)
    return pytester


def test_an_old_postgresql_baseline_matches_on_sqlite(project: pytest.Pytester) -> None:
    (project.path / "qg.json").write_text(OLD_FILE.read_text())
    result = project.runpytest("--queryguard-baseline=qg.json")
    result.assert_outcomes(passed=2)
    out = result.stdout.str()
    assert "N+1 detected" not in out
    # the two entries this project does not produce are the only stale ones
    result.stdout.fnmatch_lines(
        ["2 baseline entries in *qg.json matched no finding in this run:"]
    )
    assert "repeated-statement" not in out.split("stale baseline entries")[1]


def test_an_update_of_an_old_file_writes_the_portable_form_without_churn(
    project: pytest.Pytester,
) -> None:
    path = project.path / "qg.json"
    path.write_text(OLD_FILE.read_text())
    result = project.runpytest(
        "--queryguard-baseline=qg.json", "--queryguard-update-baseline"
    )
    result.assert_outcomes(passed=2)
    # the repeat and the lazy load stay; the two this project lacks go
    result.stdout.fnmatch_lines(["*2 entries (0 added, 2 removed)"])
    labels = {e["label"] for e in json.loads(path.read_text())["findings"]}
    assert labels == {"Order.customer", PORTABLE}
    again = project.runpytest("--queryguard-baseline=qg.json")
    again.assert_outcomes(passed=2)
    again.stdout.no_fnmatch_line("*stale baseline*")


def test_the_json_report_marks_an_old_entry_as_baselined(
    project: pytest.Pytester,
) -> None:
    (project.path / "qg.json").write_text(OLD_FILE.read_text())
    project.runpytest("--queryguard-baseline=qg.json", "--queryguard-json=out.json")
    tests = json.loads((project.path / "out.json").read_text())["tests"]
    findings = [f for test in tests.values() for f in test["findings"]]
    assert findings
    assert all(f["baselined"] for f in findings)
    # the report keeps the label as the finding has it
    labels = [f["label"] for f in findings]
    assert any(portable_sql(label) == PORTABLE for label in labels)


# --- a column added to a table keeps the entry (the select list is not kept) ---

PARENT_LOAD = "SELECT t.id, t.name FROM t WHERE t.parent_id = ?"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (PARENT_LOAD, "SELECT t.id, t.name, t.extra FROM t WHERE t.parent_id = ?"),
        # SQLAlchemy 2.0's labels and a driver's placeholders, as recorded
        (
            "SELECT t.id AS t_id, t.name AS t_name FROM t WHERE t.parent_id = %s",
            "SELECT t.id, t.name, t.extra FROM t WHERE t.parent_id = ?",
        ),
        (
            "SELECT DISTINCT t.id, t.name FROM t WHERE t.parent_id = ?",
            "SELECT DISTINCT t.id, t.name, t.extra FROM t WHERE t.parent_id = ?",
        ),
        # a joined eager load with LIMIT: SQLAlchemy selects the parent's
        # columns in a subquery, and the outer list repeats them
        (
            (
                "SELECT anon_1.id, anon_1.name, c_1.id AS id_1 FROM (SELECT t.id AS "
                "id, t.name AS name FROM t WHERE t.parent_id = ? LIMIT ?) AS anon_1 "
                "LEFT OUTER JOIN c AS c_1 ON anon_1.id = c_1.t_id"
            ),
            (
                "SELECT anon_1.id, anon_1.name, anon_1.extra, c_1.id AS id_1 FROM "
                "(SELECT t.id AS id, t.name AS name, t.extra AS extra FROM t "
                "WHERE t.parent_id = ? LIMIT ?) AS anon_1 "
                "LEFT OUTER JOIN c AS c_1 ON anon_1.id = c_1.t_id"
            ),
        ),
        # a column added to the table a joined eager load brings in
        (
            (
                "SELECT t.id, t.name, c_1.id AS id_1 FROM t LEFT OUTER JOIN c AS c_1 "
                "ON t.id = c_1.t_id WHERE t.parent_id = ?"
            ),
            (
                "SELECT t.id, t.name, c_1.id AS id_1, c_1.extra FROM t LEFT OUTER "
                "JOIN c AS c_1 ON t.id = c_1.t_id WHERE t.parent_id = ?"
            ),
        ),
    ],
)
def test_a_column_added_to_a_table_keeps_the_label(before: str, after: str) -> None:
    assert portable_sql(before) == portable_sql(after)


def test_a_column_added_to_a_table_keeps_the_baseline_entry() -> None:
    recorded = ("repeated-statement", PARENT_LOAD, "app/items.py", "load_children")
    text = baseline.dumps([recorded])
    finding = _repeat(
        "SELECT t.id, t.name, t.extra FROM t WHERE t.parent_id = ?",
        "app/items.py",
        "load_children",
    )
    new, known = baseline.split([finding], baseline.parse(text, Path("qg.json")))
    assert (new, known) == ([], [finding])


def _repeat(label: str, file: str = "a.py", function: str = "f") -> Finding:
    return Finding(
        kind="repeated-statement",
        label=label,
        file=file,
        function=function,
        message="",
    )


def test_two_statements_that_differ_only_in_columns_share_one_entry() -> None:
    # select(Item.id) and select(Item.name) with the same WHERE in one function
    a = _repeat(PARENT_LOAD)
    b = _repeat("SELECT t.extra FROM t WHERE t.parent_id = ?")
    assert baseline.key(a) == baseline.key(b)
    entries = json.loads(baseline.dumps([a.identity, b.identity]))["findings"]
    assert len(entries) == 1
    recorded = baseline.parse(baseline.dumps([a.identity]), Path("qg.json"))
    assert baseline.split([a, b], recorded) == ([], [a, b])


def test_subqueries_in_the_list_on_other_tables_keep_other_entries() -> None:
    orders = _repeat(
        "SELECT t.a, (SELECT count(*) FROM orders WHERE orders.cid = t.id) AS n "
        "FROM t WHERE t.id = ?"
    )
    payments = _repeat(
        "SELECT t.a, (SELECT count(*) FROM payments WHERE payments.cid = t.id) AS n "
        "FROM t WHERE t.id = ?"
    )
    recorded = baseline.parse(baseline.dumps([orders.identity]), Path("qg.json"))
    assert baseline.split([orders, payments], recorded) == ([payments], [orders])


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (PARENT_LOAD, "SELECT ... FROM t WHERE t.parent_id = ?"),
        ("select t.a from t", "select ... from t"),
        # DISTINCT, ALL and DISTINCT ON (...) stay
        ("SELECT DISTINCT t.a FROM t", "SELECT DISTINCT ... FROM t"),
        ("SELECT ALL t.a FROM t", "SELECT ALL ... FROM t"),
        (
            "SELECT DISTINCT ON (lower(t.a)) t.a, t.b FROM t WHERE t.x = ?",
            "SELECT DISTINCT ON (lower(t.a)) ... FROM t WHERE t.x = ?",
        ),
        # a subquery keeps its place, with its own list collapsed
        (
            "SELECT t.a FROM t WHERE t.id IN (SELECT u.t_id FROM u WHERE u.x = ?)",
            "SELECT ... FROM t WHERE t.id IN (SELECT ... FROM u WHERE u.x = ?)",
        ),
        (
            "SELECT count(*) AS n FROM (SELECT t.a, t.b FROM t WHERE t.x = ?) AS anon_1",
            "SELECT count(*) AS n FROM (SELECT ... FROM t WHERE t.x = ?) AS anon_1",
        ),
        # a subquery in the list stays, after the list: it reads another table
        (
            "SELECT t.a, (SELECT count(*) FROM u WHERE u.t = t.id) AS n FROM t",
            "SELECT ..., (SELECT count(*) FROM u WHERE u.t = t.id) FROM t",
        ),
        (
            (
                "SELECT t.a, coalesce((SELECT sum(p.x) FROM p WHERE p.t = t.id), ?) "
                "AS s, t.b, (SELECT u.a, u.b FROM u WHERE u.id IN (SELECT v.u FROM v)) "
                "AS z FROM t"
            ),
            (
                "SELECT ..., (SELECT sum(p.x) FROM p WHERE p.t = t.id), "
                "(SELECT ... FROM u WHERE u.id IN (SELECT ... FROM v)) FROM t"
            ),
        ),
        (
            "SELECT DISTINCT ON (t.a) t.a, (SELECT u.a FROM u) AS q FROM t",
            "SELECT DISTINCT ON (t.a) ..., (SELECT ... FROM u) FROM t",
        ),
        # an alias named like a keyword (Django's .annotate(order=...))
        (
            (
                'SELECT t.a AS "order", t.b AS "limit", t.c AS "from", '
                't.d AS "select" FROM t WHERE t.id = ?'
            ),
            "SELECT ... FROM t WHERE t.id = ?",
        ),
        # a list that names no column of a table does not change with one
        (
            "SELECT count(*) AS count_1 FROM t WHERE t.parent_id = ?",
            "SELECT count(*) AS count_1 FROM t WHERE t.parent_id = ?",
        ),
        ("SELECT ? AS a FROM t WHERE t.id = ? LIMIT ?", None),
        ("SELECT * FROM t WHERE t.id = ?", None),
        ("SELECT id, name FROM t WHERE id = ?", None),
        ("SELECT EXTRACT(year FROM t.c) FROM t", None),
        # no FROM at the list's own depth
        ("SELECT ?", None),
        ("SELECT ? UNION SELECT a.x FROM a", "SELECT ? UNION SELECT ... FROM a"),
        (
            "(SELECT t.a FROM t) UNION (SELECT u.a FROM u)",
            "(SELECT ... FROM t) UNION (SELECT ... FROM u)",
        ),
        # FROM in a function, in IS DISTINCT FROM, a comment or a quoted name
        ("SELECT t.a, EXTRACT(year FROM t.c) AS y FROM t", "SELECT ... FROM t"),
        ("SELECT t.a IS DISTINCT FROM t.b AS d FROM t", "SELECT ... FROM t"),
        ("/* from ( */ SELECT t.a FROM t", "/* from ( */ SELECT ... FROM t"),
        ('SELECT t."from", "c d".x FROM t, "c d"', 'SELECT ... FROM t, "c d"'),
        # WITH: only a SELECT statement
        (
            "WITH q AS (SELECT t.a FROM t) SELECT q.a FROM q",
            "WITH q AS (SELECT ... FROM t) SELECT ... FROM q",
        ),
        ("WITH q AS (SELECT t.a FROM t) INSERT INTO u (a) SELECT q.a FROM q", None),
        # other statements are unchanged
        ("INSERT INTO u (a) SELECT t.a FROM t", None),
        ("UPDATE t SET a=? WHERE t.id IN (SELECT u.id FROM u)", None),
        ("DELETE FROM t WHERE t.id IN (SELECT u.id FROM u)", None),
        # unbalanced text does not raise
        ("SELECT DISTINCT ON (t.a", None),
        ("SELECT t.a FROM (SELECT u.a FROM u", "SELECT ... FROM (SELECT ... FROM u"),
        ("SELECT t.a) FROM t", None),
    ],
)
def test_select_lists(sql: str, expected: str | None) -> None:
    expected = sql if expected is None else expected
    assert portable_sql(sql) == expected
    assert portable_sql(expected) == expected  # applying it again changes nothing


# the models after a migration that adds a column to customers
WITH_NOTE = MODELS.replace(
    "    name: Mapped[str]\n",
    "    name: Mapped[str]\n    note: Mapped[str | None]\n",
    1,
)


def test_a_migration_that_adds_a_column_keeps_the_baseline(
    project: pytest.Pytester,
) -> None:
    assert WITH_NOTE != MODELS
    project.runpytest(
        "--queryguard-baseline=qg.json", "--queryguard-update-baseline"
    ).assert_outcomes(passed=2)
    project.makepyfile(qgmodels=WITH_NOTE)
    result = project.runpytest("--queryguard-baseline=qg.json")
    result.assert_outcomes(passed=2)
    assert "N+1 detected" not in result.stdout.str()
    result.stdout.no_fnmatch_line("*stale baseline*")
    again = project.runpytest(
        "--queryguard-baseline=qg.json", "--queryguard-update-baseline"
    )
    again.stdout.fnmatch_lines(["*2 entries (0 added, 0 removed)"])


def test_a_file_with_the_full_select_list_matches_after_a_migration(
    project: pytest.Pytester,
) -> None:
    # written by 1.1 or 1.2, which kept the columns, before note was added
    path = project.path / "qg.json"
    path.write_text(
        baseline.dumps(
            [("relationship-load", "Order.customer", "test_a.py", "test_loop")]
        ).replace(
            "  ]",
            '    ,{"kind": "repeated-statement", "label": "' + SQLITE_21 + '", '
            '"file": "test_a.py", "function": "test_repeat"}\n  ]',
        )
    )
    assert SQLITE_21 in path.read_text()
    project.makepyfile(qgmodels=WITH_NOTE)
    result = project.runpytest("--queryguard-baseline=qg.json")
    result.assert_outcomes(passed=2)
    assert "N+1 detected" not in result.stdout.str()
    result.stdout.no_fnmatch_line("*stale baseline*")
    # an update writes the entry once, in the short form, as kept
    update = project.runpytest(
        "--queryguard-baseline=qg.json", "--queryguard-update-baseline"
    )
    update.stdout.fnmatch_lines(["*2 entries (0 added, 0 removed)"])
    labels = {e["label"] for e in json.loads(path.read_text())["findings"]}
    assert labels == {"Order.customer", PORTABLE}


TWO_LISTS = """
from sqlalchemy import select
from qgmodels import Customer, make_sync_session


def test_two_lists():
    session = make_sync_session()
    for name in ("customer 1", "customer 2") * 3:
        session.scalars(select(Customer.id).where(Customer.name == name)).all()
        session.scalars(select(Customer.name).where(Customer.name == name)).all()
"""


def test_statements_that_differ_only_in_columns_share_an_entry_in_a_run(
    pytester: pytest.Pytester,
) -> None:
    pytester.makepyfile(qgmodels=MODELS, test_b=TWO_LISTS)
    update = pytester.runpytest(
        "--queryguard-baseline=qg.json", "--queryguard-update-baseline"
    )
    update.stdout.fnmatch_lines(["*qg.json: 1 entry (1 added, 0 removed)"])
    result = pytester.runpytest(
        "--queryguard-baseline=qg.json", "--queryguard-json=out.json"
    )
    result.assert_outcomes(passed=1)
    result.stdout.no_fnmatch_line("*stale baseline*")
    tests = json.loads((pytester.path / "out.json").read_text())["tests"]
    findings = [f for test in tests.values() for f in test["findings"]]
    # the report keeps both, each with its own label, both baselined
    assert len({f["label"] for f in findings}) == 2
    assert all(f["baselined"] for f in findings)


@pytest.mark.parametrize(
    "values",
    [
        "IN ((?, ?), (?, ?))",
        "IN ((?,?),(?,?))",
        "IN((?, ?))",
        "in ( ( ?, ? ) , ( ?, ? ) )",
        "IN (VALUES (?, ?), (?, ?))",
        "IN (VALUES(?,?),(?,?))",
        "IN ((-?, ?), (?, - ?))",
        "IN (-?, ?)",
        "IN ((CAST(? AS INTEGER), CAST(? AS VARCHAR(?))), (CAST(? AS INTEGER), ?))",
        "IN ((CAST(%(p_1)s AS NUMERIC(?, ?)), %(p_2)s::NUMERIC(?, ?)))",
        "IN ((CAST($1::INTEGER AS TIMESTAMP(?) WITH TIME ZONE), $2::shop.mood[]))",
        "IN (...)",
    ],
)
def test_a_list_spelled_out_by_an_old_label_is_collapsed(values: str) -> None:
    sql = f"SELECT count(*) FROM t WHERE (t.a, t.b) {values} AND t.c = ?"
    expected = "SELECT count(*) FROM t WHERE (t.a, t.b) IN (...) AND t.c = ?"
    assert portable_sql(sql) == expected
    assert portable_sql(expected) == expected


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT count(*) FROM t WHERE t.a IN (SELECT max(id) FROM u)",
        "SELECT count(*) FROM t WHERE (t.a, t.b) IN ((?, lower(?)))",
        "SELECT count(*) FROM t WHERE f(t.a, ?) = ?",
        "INSERT INTO t (a, b) VALUES (?, ?), (?, ?)",
    ],
)
def test_other_parentheses_are_kept(sql: str) -> None:
    assert portable_sql(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT a/* note */FROM t WHERE a = ?",
        "SELECT /* app:web */ a FROM t WHERE a = ?",
        "SELECT a FROM [x--y] WHERE b = ?",
        "/* ping */",
        "-- ping",
    ],
)
def test_a_comment_stays_in_the_label(sql: str) -> None:
    # as in 1.5.0, so that baselines and ignores with a comment still match
    assert normalize(sql) == sql
    assert portable_sql(sql) == sql
    assert label_matches(sql, normalize(sql))


def test_comment_marks_in_a_name_or_a_string_cut_nothing_off() -> None:
    assert normalize("SELECT a FROM `x--y` WHERE b = 1") == (
        "SELECT a FROM `x--y` WHERE b = ?"
    )
    assert portable_sql("SELECT a FROM `x--y` WHERE b = ?") == (
        'SELECT a FROM "x--y" WHERE b = ?'
    )
    assert normalize(r"SELECT a FROM t WHERE b = 'it\'s -- x' AND c = 1").endswith(
        "AND c = ?"
    )
