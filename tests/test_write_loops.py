from __future__ import annotations

import weakref

import pytest
from sqlalchemy import (
    Connection,
    Engine,
    create_engine,
    event,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from pytest_queryguard import NPlusOneDetected, record_queries
from pytest_queryguard.collector import QueryCollector
from pytest_queryguard.detectors import WriteLoopFinding, _value_rows, detect
from pytest_queryguard.events import CallSite, StatementEvent
from pytest_queryguard.messages import make_findings
from tests.models import Base, Customer, make_sync_session

# pytester runs sessions in-process, so the outer plugin sees their queries too.
pytestmark = pytest.mark.allow_nplusone

SITE = CallSite(filename="app.py", lineno=10, function="save_all")
OTHER = CallSite(filename="app.py", lineno=20, function="elsewhere")
INSERT = "INSERT INTO log (msg) VALUES (?)"
CTE_DELETE = "WITH c AS (SELECT ? AS id) DELETE FROM log WHERE id IN (SELECT id FROM c)"


def _stmts(
    sql: str, n: int, site: CallSite | None = SITE, executemany: bool = False
) -> list[StatementEvent]:
    return [
        StatementEvent(sql, site, None, parameters=(i,), executemany=executemany)
        for i in range(n)
    ]


def _loops(
    statements: list[StatementEvent], threshold: int | None = 5
) -> list[WriteLoopFinding]:
    c = QueryCollector()
    c.statements.extend(statements)
    found = detect(
        c, relationship_threshold=2, repeat_threshold=5, write_loop_threshold=threshold
    )
    return [f for f in found if isinstance(f, WriteLoopFinding)]


# ------------------------------------------------------------- the rule


def test_off_by_default() -> None:
    assert _loops(_stmts(INSERT, 50), threshold=None) == []


@pytest.mark.parametrize(
    ("sql", "verb"),
    [
        (INSERT, "INSERT"),
        ("UPDATE log SET msg = ? WHERE log.id = ?", "UPDATE"),
        ("DELETE FROM log WHERE log.id = ?", "DELETE"),
        ("  insert into log (msg) values (?)", "INSERT"),
        ("REPLACE INTO log (id, msg) VALUES (?, ?)", "REPLACE"),
        ("MERGE INTO log USING u ON log.id = ? WHEN MATCHED THEN DELETE", "MERGE"),
        (
            (
                "WITH c AS (SELECT id FROM u WHERE id = ?) "
                "UPDATE log SET msg = ? WHERE id IN (SELECT id FROM c)"
            ),
            "UPDATE",
        ),
        (
            (
                "WITH new AS (INSERT INTO log (msg) VALUES (?) RETURNING id) "
                "SELECT id FROM new"
            ),
            "INSERT",
        ),
    ],
)
def test_row_by_row_writes_are_reported(sql: str, verb: str) -> None:
    (finding,) = _loops(_stmts(sql, 6))
    assert finding.verb == verb
    assert finding.count == 6
    assert finding.first == SITE


def test_below_the_threshold_is_not_reported() -> None:
    assert _loops(_stmts(INSERT, 4)) == []
    assert len(_loops(_stmts(INSERT, 4), threshold=4)) == 1


def test_a_single_statement_is_not_reported() -> None:
    assert _loops(_stmts(INSERT, 1), threshold=2) == []


def test_executemany_is_not_a_loop() -> None:
    assert _loops(_stmts(INSERT, 20, executemany=True)) == []


def test_multi_row_values_are_already_batched() -> None:
    sql = "INSERT INTO log (msg) VALUES (?), (?), (?) RETURNING id"
    assert _loops(_stmts(sql, 20)) == []


def test_selects_are_not_write_loops() -> None:
    assert _loops(_stmts("SELECT * FROM log WHERE id = ?", 20)) == []


def _chunks(sql: str, size: int, runs: int = 6) -> list[StatementEvent]:
    text = sql.format(", ".join("?" * size))
    return [
        StatementEvent(text, SITE, None, parameters=("x", *range(i, i + size)))
        for i in range(0, size * runs, size)
    ]


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM log WHERE kind = ? AND id IN ({})",
        "UPDATE log SET msg = ? WHERE id IN ({})",
        "INSERT INTO old (kind, id) SELECT ?, id FROM log WHERE id IN ({})",
    ],
)
def test_chunks_of_keys_are_already_batched(sql: str) -> None:
    assert _loops(_chunks(sql, 100)) == []
    # a few keys each: one item's own rows, as for the repeat rules
    assert len(_loops(_chunks(sql, 3))) == 1


def test_the_same_chunk_again_is_a_write_loop() -> None:
    chunk = _chunks("DELETE FROM log WHERE kind = ? AND id IN ({})", 100, runs=1)
    assert len(_loops(chunk * 6)) == 1


def test_each_call_site_is_counted_on_its_own() -> None:
    statements = _stmts(INSERT, 3) + _stmts(INSERT, 3, OTHER)
    assert _loops(statements) == []
    found = _loops(statements, threshold=3)
    assert sorted(f.first.function for f in found if f.first) == [
        "elsewhere",
        "save_all",
    ]


def test_different_statement_shapes_are_counted_separately() -> None:
    statements = _stmts(INSERT, 3) + _stmts("INSERT INTO other (a) VALUES (?)", 3)
    assert _loops(statements) == []


def test_literal_values_do_not_make_a_new_shape() -> None:
    statements = [
        StatementEvent(f"INSERT INTO log (msg) VALUES ('m{i}')", SITE, None)
        for i in range(6)
    ]
    assert len(_loops(statements)) == 1


def test_an_unknown_call_site_still_counts() -> None:
    (finding,) = _loops(_stmts(INSERT, 6, site=None))
    assert finding.first is None


@pytest.mark.parametrize(
    ("sql", "rows"),
    [
        ("INSERT INTO t (a) VALUES (?)", 1),
        ("INSERT INTO t (a) VALUES (?), (?)", 2),
        ("INSERT INTO t (a, b) VALUES (?, now()), (?, now()), (?, now())", 3),
        ("INSERT INTO t (a) VALUES ('x), (y') RETURNING id", 1),
        ("INSERT INTO t (a) VALUES ('it''s (a), (b)')", 1),
        ("INSERT INTO t (a) VALUES (coalesce(?, (1))) ON CONFLICT DO NOTHING", 1),
        ("INSERT INTO t (a) SELECT a FROM u", 1),
        ("INSERT INTO t DEFAULT VALUES", 1),
        ("INSERT INTO t (a) VALUES (?),\n (?)", 2),
        # a column or a table named "values" is not the VALUES list
        ('INSERT INTO t (id, "values") VALUES (?, ?), (?, ?)', 2),
        ("INSERT INTO t (id, `values`) VALUES (?, ?), (?, ?)", 2),
        ("INSERT INTO t (values, id) VALUES (?, ?), (?, ?), (?, ?)", 3),
        ('INSERT INTO "values" (id) VALUES (?), (?)', 2),
        ("INSERT INTO values (id) VALUES (?), (?)", 2),
        ("INSERT INTO t (id, values) VALUES (?, ?)", 1),
        ("UPDATE t SET a = 'values (1), (2)' WHERE id = ?", 1),
        (
            (
                "INSERT INTO t (a, b) VALUES (?, ?) "
                "ON DUPLICATE KEY UPDATE a = VALUES(a), b = VALUES(b)"
            ),
            1,
        ),
        # rows to write that another part of the statement holds
        ("INSERT INTO t SELECT * FROM (VALUES (?, ?), (?, ?)) AS v (a, b)", 2),
        ("WITH v(a) AS (VALUES (?), (?)) INSERT INTO t SELECT a FROM v", 2),
        ("WITH n AS (INSERT INTO t VALUES (?), (?) RETURNING a) SELECT 1", 2),
        (
            (
                "WITH v(id, a) AS (VALUES (?, ?), (?, ?)) "
                "UPDATE t SET a = v.a FROM v WHERE t.id = v.id AND t.org = ?"
            ),
            2,
        ),
        (
            (
                "WITH v(id, a) AS (VALUES (?, ?), (?, ?)) UPDATE t SET a = "
                "(SELECT a FROM v WHERE v.id = t.id) WHERE id IN (SELECT id FROM v)"
            ),
            2,
        ),
        ("DELETE FROM t USING (VALUES (?), (?)) AS v(id) WHERE t.id = v.id", 2),
        (
            (
                "MERGE INTO t USING (VALUES (?, ?), (?, ?)) AS v(id, a) "
                "ON t.id = v.id WHEN NOT MATCHED THEN INSERT (id, a) VALUES (v.id, v.a)"
            ),
            2,
        ),
        # a list that is not what one statement writes: a filter, a fixed table
        ("WITH k(v) AS (VALUES (1), (2)) UPDATE t SET a = ? WHERE id = ?", 1),
        ("WITH k(v) AS (VALUES (?), (?)) UPDATE t SET a = ? WHERE id = ?", 1),
        ("WITH k(v) AS (VALUES (?), (?)) UPDATE t SET a = 1 WHERE id = 5", 1),
        ("WITH k(v) AS (VALUES (?), (?)) UPDATE t SET a = 1 WHERE id = 'x'", 1),
        ("WITH k(v) AS (VALUES (?), (?)) DELETE FROM t WHERE id = 'x' AND b", 1),
        ("WITH k(v) AS (VALUES (?), (?)) DELETE FROM t WHERE t.id = %(id)s", 1),
        ("WITH k(v) AS (VALUES (1), (2)) INSERT INTO t (a) VALUES (?)", 1),
        ("UPDATE t SET a = ? WHERE id = ? AND k IN (VALUES (?), (?))", 1),
        ("INSERT INTO t SELECT ? WHERE (?, ?) IN (VALUES (1, 2), (3, 4))", 1),
        (
            (
                "WITH k(v) AS (VALUES (1), (2)), n AS "
                "(INSERT INTO t VALUES (?) RETURNING id) SELECT id FROM n"
            ),
            1,
        ),
    ],
)
def test_value_rows(sql: str, rows: int) -> None:
    assert _value_rows(sql) == rows


def test_the_finding_message_and_identity() -> None:
    (finding,) = make_findings(_loops(_stmts(INSERT, 6)))  # type: ignore[arg-type]
    assert finding.kind == "write-loop"
    assert finding.label == "INSERT INTO log (msg) VALUES (?)"
    assert finding.function == "save_all"
    assert finding.count == 6
    assert "the same INSERT ran 6 times, one row at a time" in finding.message
    assert "session.add_all(rows)" in finding.message
    assert "bulk insert" in finding.message


@pytest.mark.parametrize(
    ("sql", "advice"),
    [
        ("UPDATE log SET msg = ? WHERE id = ?", "update(Model)"),
        ("DELETE FROM log WHERE id = ?", "DELETE ... WHERE id IN (...)"),
        (CTE_DELETE, "DELETE ... WHERE id IN (...)"),
        ("REPLACE INTO log (id) VALUES (?)", "bulk insert"),
    ],
)
def test_the_advice_follows_the_verb(sql: str, advice: str) -> None:
    (finding,) = make_findings(_loops(_stmts(sql, 6)))  # type: ignore[arg-type]
    assert advice in finding.message


@pytest.mark.parametrize(
    "sql", [INSERT, "REPLACE INTO log (id) VALUES (?)", CTE_DELETE]
)
def test_a_write_loop_is_not_a_repeated_statement_too(sql: str) -> None:
    c = QueryCollector()
    c.statements.extend(_stmts(sql, 10))
    found = detect(
        c, relationship_threshold=2, repeat_threshold=5, write_loop_threshold=5
    )
    assert [type(f).__name__ for f in found] == ["WriteLoopFinding"]


# ------------------------------------------------- through real statements


@pytest.fixture
def engine() -> Engine:
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("create table log (id integer primary key, msg text)"))
    return engine


def test_core_inserts_in_a_loop(engine: Engine) -> None:
    with engine.begin() as conn, record_queries() as log:
        for i in range(6):
            conn.execute(text("insert into log (msg) values (:m)"), {"m": str(i)})
    log.assert_no_nplusone(write_loop_threshold=7)
    with pytest.raises(NPlusOneDetected, match="the same INSERT ran 6 times"):
        log.assert_no_nplusone(write_loop_threshold=6)
    log.assert_no_nplusone()  # off by default


def test_core_executemany_and_one_statement_are_fine(engine: Engine) -> None:
    with engine.begin() as conn, record_queries() as log:
        conn.execute(
            text("insert into log (msg) values (:m)"), [{"m": str(i)} for i in range(9)]
        )
        conn.execute(text("insert into log (msg) values ('single')"))
    log.assert_no_nplusone(write_loop_threshold=2)


def test_core_updates_in_a_loop(engine: Engine) -> None:
    with engine.begin() as conn, record_queries() as log:
        for i in range(1, 7):
            conn.execute(text("update log set msg = 'x' where id = :i"), {"i": i})
    with pytest.raises(NPlusOneDetected, match="the same UPDATE ran 6 times"):
        log.assert_no_nplusone(write_loop_threshold=5)


def test_orm_add_and_flush_per_row() -> None:
    session = make_sync_session()
    with record_queries() as log:
        for i in range(6):
            session.add(Customer(id=100 + i, name=f"c{i}"))
            session.flush()
    with pytest.raises(NPlusOneDetected, match="the same INSERT ran 6 times"):
        log.assert_no_nplusone(write_loop_threshold=5)


def test_orm_add_all_and_one_flush_is_not_a_loop() -> None:
    session = make_sync_session()
    with record_queries() as log:
        session.add_all(Customer(id=100 + i, name=f"c{i}") for i in range(20))
        session.flush()
    log.assert_no_nplusone(write_loop_threshold=2)


def test_orm_bulk_insert_and_update_are_not_loops() -> None:
    session = make_sync_session()
    with record_queries() as log:
        session.execute(
            insert(Customer), [{"id": 100 + i, "name": f"c{i}"} for i in range(20)]
        )
        session.execute(
            update(Customer), [{"id": 100 + i, "name": f"d{i}"} for i in range(20)]
        )
        for customer in session.scalars(select(Customer)):
            customer.name = "changed"
        session.flush()
    log.assert_no_nplusone(write_loop_threshold=2)


@pytest.mark.parametrize("bad", [0, 1, -3, True, "5", 2.5])
def test_assert_no_nplusone_rejects_a_bad_write_loop_threshold(bad: object) -> None:
    with record_queries() as log:
        pass
    with pytest.raises(ValueError, match="write_loop_threshold"):
        log.assert_no_nplusone(write_loop_threshold=bad)  # type: ignore[arg-type]


# ------------------------------------------------------------- the plugin

BODY = """
from sqlalchemy import create_engine, text


{marker}
def test_rows():
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.execute(text("create table log (id integer primary key, msg text)"))
            for i in range(6):
                conn.execute(text("insert into log (msg) values (:m)"), {{"m": str(i)}})
    finally:
        engine.dispose()
"""


def _write(pytester: pytest.Pytester, marker: str = "") -> None:
    pytester.makepyfile(test_a=BODY.format(marker=marker))


def test_the_plugin_leaves_write_loops_alone_by_default(
    pytester: pytest.Pytester,
) -> None:
    _write(pytester)
    pytester.runpytest().assert_outcomes(passed=1)


def test_the_ini_option_turns_write_loop_detection_on(
    pytester: pytest.Pytester,
) -> None:
    _write(pytester)
    pytester.makeini("[pytest]\nqueryguard_write_loop_threshold = 5\n")
    result = pytester.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(
        [
            "*N+1 detected*",
            "*the same INSERT ran 6 times, one row at a time*",
            "*first at test_a.py:*in test_rows*",
            "*session.add_all(rows)*",
        ]
    )


def test_the_threshold_is_respected(pytester: pytest.Pytester) -> None:
    _write(pytester)
    pytester.makeini("[pytest]\nqueryguard_write_loop_threshold = 7\n")
    pytester.runpytest().assert_outcomes(passed=1)


@pytest.mark.parametrize("value", ["1", "x", "-5"])
def test_the_ini_option_is_validated(pytester: pytest.Pytester, value: str) -> None:
    _write(pytester)
    pytester.makeini(f"[pytest]\nqueryguard_write_loop_threshold = {value}\n")
    result = pytester.runpytest()
    assert result.ret != 0
    result.stderr.fnmatch_lines(["*queryguard_write_loop_threshold must be*"])


def test_ignore_by_kind(pytester: pytest.Pytester) -> None:
    _write(pytester)
    pytester.makeini(
        "[pytest]\nqueryguard_write_loop_threshold = 5\n"
        "queryguard_ignore = write-loop insert into log*\n"
    )
    pytester.runpytest().assert_outcomes(passed=1)


def test_the_marker_ignores_by_kind(pytester: pytest.Pytester) -> None:
    _write(pytester, '@pytest.mark.allow_nplusone(kind="write-loop")')
    pytester.makepyfile(
        test_a="import pytest\n"
        + BODY.format(marker='@pytest.mark.allow_nplusone(kind="write-loop")')
    )
    pytester.makeini("[pytest]\nqueryguard_write_loop_threshold = 5\n")
    pytester.runpytest().assert_outcomes(passed=1)


def test_fail_on_can_make_write_loops_a_warning(pytester: pytest.Pytester) -> None:
    _write(pytester)
    pytester.makeini(
        "[pytest]\nqueryguard_write_loop_threshold = 5\n"
        "queryguard_fail_on = relationship-load\n"
    )
    result = pytester.runpytest()
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*the same INSERT ran 6 times*"])


def test_fail_on_can_make_write_loops_the_only_failure(
    pytester: pytest.Pytester,
) -> None:
    _write(pytester)
    pytester.makeini(
        "[pytest]\nqueryguard_write_loop_threshold = 5\n"
        "queryguard_fail_on = write-loop\n"
    )
    pytester.runpytest().assert_outcomes(failed=1)


def test_warn_mode_warns(pytester: pytest.Pytester) -> None:
    _write(pytester)
    pytester.makeini("[pytest]\nqueryguard_write_loop_threshold = 5\n")
    pytester.runpytest("--queryguard-mode=warn").assert_outcomes(passed=1, warnings=1)


# ----------------------------------------- one flush that SQLAlchemy cannot batch


def _unbatched_session() -> Session:
    """A session whose dialect has no insertmanyvalues: new rows whose primary
    key the database makes are inserted one statement per row."""
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        use_insertmanyvalues=False,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(engine, expire_on_commit=False)()
    weakref.finalize(engine, engine.pool.dispose)  # see tests/models.py
    return session


def test_add_all_and_one_flush_without_insertmanyvalues_is_not_a_loop() -> None:
    session = _unbatched_session()
    with record_queries() as log:
        session.add_all([Customer(name=f"c{i}") for i in range(20)])
        session.flush()
    inserts = [s for s in log if s.sql.lstrip().startswith("INSERT")]
    assert len(inserts) == 20  # the premise: one INSERT per row from one flush
    log.assert_no_nplusone(write_loop_threshold=2)


# Writes that do not start with INSERT, UPDATE or DELETE, sent once per row by
# the application's own hook inside the flush.
FLUSH_WRITES = [
    "INSERT INTO audit (name) VALUES (:n)",
    "REPLACE INTO audit (name) VALUES (:n)",
    "WITH c AS (SELECT :n AS n) INSERT INTO audit (name) SELECT n FROM c",
    "/* audit */ WITH c AS (SELECT :n AS n) INSERT INTO audit (name) SELECT n FROM c",
]


def _audited(sql: str) -> Session:
    session = _unbatched_session()
    session.execute(text("CREATE TABLE audit (name TEXT)"))

    def audit(mapper: object, connection: Connection, target: Customer) -> None:
        connection.execute(text(sql), {"n": target.name})

    event.listen(Customer, "after_insert", audit)
    session.info["remove"] = lambda: event.remove(Customer, "after_insert", audit)
    return session


@pytest.mark.sqlite_only("REPLACE and WITH ... INSERT")
@pytest.mark.parametrize("sql", FLUSH_WRITES)
def test_the_writes_of_a_hook_in_one_flush_are_not_a_loop(sql: str) -> None:
    session = _audited(sql)
    try:
        with record_queries() as log:
            session.add_all([Customer(name=f"c{i}") for i in range(6)])
            session.flush()
        log.assert_no_nplusone(repeat_threshold=2, write_loop_threshold=2)
        with record_queries() as log:
            for i in range(6):
                session.add(Customer(name=f"d{i}"))
                session.flush()
        with pytest.raises(AssertionError, match="audit"):
            log.assert_no_nplusone(write_loop_threshold=2)
    finally:
        session.info["remove"]()


def test_a_flush_per_row_without_insertmanyvalues_is_still_a_loop() -> None:
    session = _unbatched_session()
    with record_queries() as log:
        for i in range(6):
            session.add(Customer(name=f"c{i}"))
            session.flush()
    with pytest.raises(NPlusOneDetected, match="the same INSERT ran 6 times"):
        log.assert_no_nplusone(write_loop_threshold=5)


def test_a_commit_per_row_is_still_a_loop() -> None:
    session = _unbatched_session()
    with record_queries() as log:
        for i in range(6):
            session.add(Customer(name=f"c{i}"))
            session.commit()
    with pytest.raises(NPlusOneDetected, match="the same INSERT ran 6 times"):
        log.assert_no_nplusone(write_loop_threshold=5)


def test_two_unbatched_flushes_are_two_units_not_one_loop() -> None:
    session = _unbatched_session()
    with record_queries() as log:
        for _ in range(2):
            session.add_all([Customer(name=f"c{i}") for i in range(10)])
            session.flush()
    log.assert_no_nplusone(write_loop_threshold=5)
    with pytest.raises(NPlusOneDetected, match="the same INSERT ran 2 times"):
        log.assert_no_nplusone(write_loop_threshold=2)


def test_statements_outside_a_flush_carry_no_flush_token() -> None:
    # statements outside any flush carry no flush token and count one by one
    stmts = _stmts(INSERT, 6)
    assert all(s.flush is None for s in stmts)
    assert len(_loops(stmts)) == 1


def test_without_flush_detection_the_old_behavior_remains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # if a SQLAlchemy release moves Session._flush, statements get no token
    from pytest_queryguard import callsite

    monkeypatch.setattr(callsite, "_session_file", lambda: None)
    session = _unbatched_session()
    with record_queries() as log:
        session.add_all([Customer(name=f"c{i}") for i in range(6)])
        session.flush()
    with pytest.raises(NPlusOneDetected, match="the same INSERT ran 6 times"):
        log.assert_no_nplusone(write_loop_threshold=5)


# -------------------------- several rows per statement, other than with VALUES


def _runs(sql: str, params: list[object]) -> list[StatementEvent]:
    return [StatementEvent(sql, SITE, None, parameters=p) for p in params]


@pytest.mark.parametrize(
    "sql",
    [
        # Django's bulk_create() on PostgreSQL, since 5.2
        "INSERT INTO t (a, b) SELECT * FROM UNNEST((%s)::integer[], (%s)::text[])",
        "INSERT INTO t (a, b) SELECT unnest(%s), %s",
        "UPDATE t SET a = v.a FROM unnest(%s, %s) AS v(id, a) WHERE t.id = v.id",
    ],
)
def test_the_rows_of_an_unnest_are_already_batched(sql: str) -> None:
    assert _loops(_runs(sql, [([i, i + 1], ["a", "b"]) for i in range(6)])) == []
    # one row per statement is a loop
    assert len(_loops(_runs(sql, [([i], ["a"]) for i in range(6)]))) == 1


def test_the_arrays_of_an_unnest_may_be_named() -> None:
    sql = "INSERT INTO t (a) SELECT unnest(%(ids)s)"
    assert _loops(_runs(sql, [{"ids": [i, i + 1]} for i in range(6)])) == []


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO t (id, tags) VALUES (%s, %s)",
        "UPDATE t SET a = 1 WHERE id = %s AND k IN (SELECT unnest(%s))",
        "WITH k AS (SELECT unnest(%s) AS v) UPDATE t SET a = 1 WHERE id = %s",
        "INSERT INTO t (id) SELECT %s WHERE 1 IN (SELECT unnest(%s))",
        "INSERT INTO t (id) SELECT %s WHERE 1 IN ( SELECT unnest(%s))",
        "INSERT INTO t (id) SELECT %s WHERE 1 IN (SELECT x FROM unnest(%s) AS x)",
        "INSERT INTO t (id) SELECT %s FROM u WHERE u.k = ANY (SELECT unnest(%s))",
        "INSERT INTO t (id) SELECT %s FROM u JOIN unnest(%s) AS k ON k = u.k",
        "INSERT INTO t (id) SELECT %s FROM u, unnest(%s) AS k WHERE k = u.k",
        "DELETE FROM t WHERE id = %s AND EXISTS (SELECT 1 FROM unnest(%s) AS x)",
        "DELETE FROM t WHERE org = %s OR k IN (SELECT x FROM unnest(%s) AS x)",
        "UPDATE t SET a = 1 WHERE t.id = %s AND k = ANY (SELECT unnest(%s))",
        "UPDATE t SET a = 1 FROM unnest(%s) AS k WHERE t.k = k AND t.id = %s",
    ],
)
def test_an_array_for_something_else_does_not_make_several_rows(sql: str) -> None:
    array_first = sql.index("unnest") < sql.index("%s") if "unnest" in sql else False
    params: list[object] = [
        (["a", "b"], i) if array_first else (i, ["a", "b"]) for i in range(6)
    ]
    assert len(_loops(_runs(sql, params))) == 1


@pytest.mark.parametrize(
    ("sql", "params"),
    [
        ("INSERT INTO t (id, tags) SELECT unnest(%s), %s", ([1], ["a", "b"])),
        ("INSERT INTO t (tags, id) SELECT %s, unnest(%s)", (["a", "b"], [1])),
        ("INSERT INTO t (id, tags) SELECT unnest($2::int[]), $1", (["a", "b"], [1])),
        (
            "INSERT INTO t (id, tags) SELECT unnest(%(ids)s), %(tags)s",
            {"ids": [1], "tags": ["a", "b"]},
        ),
    ],
)
def test_only_the_arrays_inside_the_unnest_are_rows(sql: str, params: object) -> None:
    assert len(_loops(_runs(sql, [params] * 6))) == 1


CASE = "UPDATE t SET a = CASE {} ELSE NULL END WHERE t.id IN ({})"


@pytest.mark.parametrize("branch", ["WHEN (t.id = ?) THEN ?", "WHEN t.id = ? THEN ?"])
def test_an_update_with_a_case_per_key_is_already_batched(branch: str) -> None:
    # Django's bulk_update(), and case({id: value}, value=T.id)
    branches = " ".join([branch] * 3)
    sql = CASE.format(branches, "?, ?, ?")
    assert _loops(_stmts(sql, 6)) == []
    assert _loops(_stmts(sql.replace("SET", f"SET b = CASE {branches} END,"), 6)) == []


@pytest.mark.parametrize(
    "sql",
    [
        CASE.format("WHEN t.id = ? THEN ?", "?"),  # one row
        # a CASE over something else than the rows
        "UPDATE t SET a = CASE WHEN b > ? THEN ? WHEN b < ? THEN ? END WHERE id = ?",
        CASE.format("WHEN b > ? THEN ?", "?, ?, ?"),
        CASE.format("WHEN b = ? THEN ? WHEN b = ? THEN ?", "?, ?"),
        (
            "UPDATE t SET a = CASE WHEN b > ? THEN ? WHEN b < ? THEN ? END "
            "WHERE id = ? AND kind IN (?, ?)"
        ),
        (
            "UPDATE t SET a = CASE WHEN kind = ? THEN ? WHEN kind = ? THEN ? END "
            "WHERE id = ? AND kind IN (?, ?)"
        ),
        (
            "MERGE INTO t USING u ON t.id = ? AND u.k IN (?, ?) WHEN MATCHED THEN "
            "UPDATE SET a = ? WHEN NOT MATCHED THEN INSERT (id) VALUES (?)"
        ),
        (
            "INSERT INTO t (a) SELECT CASE WHEN id = ? THEN ? WHEN id = ? THEN ? END "
            "FROM u WHERE id IN (?, ?)"
        ),
    ],
)
def test_other_updates_with_a_case_are_write_loops(sql: str) -> None:
    assert len(_loops(_stmts(sql, 6))) == 1


@pytest.mark.parametrize("cast", ["", "::INTEGER"])
def test_an_update_with_a_simple_case_per_key_is_already_batched(cast: str) -> None:
    # case({id: value}, value=T.id)
    branches = f"WHEN %s{cast} THEN %s " * 3
    sql = f"UPDATE t SET a=CASE t.id {branches}END WHERE t.id IN (%s, %s, %s)"
    assert _loops(_stmts(sql, 6)) == []
    other = sql.replace("CASE t.id", "CASE t.kind")
    assert len(_loops(_stmts(other, 6))) == 1


def test_a_name_in_backticks_may_hold_comment_marks() -> None:
    assert _value_rows("INSERT INTO `a--b` (x) VALUES (?), (?)") == 2
    assert _value_rows("INSERT INTO `it's` (x) VALUES (?), (?)") == 2


def test_the_rows_of_a_values_row_are_counted() -> None:
    # MySQL 8
    assert _value_rows("INSERT INTO t (a, b) VALUES ROW(?, ?), ROW(?, ?)") == 2
    assert _value_rows("INSERT INTO t (a, b) VALUES ROW(?, ?)") == 1
    table = "INSERT INTO t SELECT * FROM (VALUES ROW (?, ?), ROW (?, ?)) AS v"
    assert _value_rows(table) == 2
    # one row that holds composite values (PostgreSQL)
    assert _value_rows("INSERT INTO t (a, b) VALUES (ROW(?, ?), ROW(?, ?))") == 1
