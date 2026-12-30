"""Raw SQL run in a loop, as people write it: the advice, applied as it is
printed, gives the rows of the loop. On SQLite, and on a PostgreSQL or MySQL
server when one is configured."""

from __future__ import annotations

import dataclasses
import itertools
import os
import re
import textwrap
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import (
    Connection,
    String,
    case,
    create_engine,
    func,
    select,
    text,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, aliased, mapped_column
from sqlalchemy.pool import StaticPool

from pytest_queryguard import (
    QueryBudgetExceeded,
    assert_queries_do_not_grow,
    keys,
    record_queries,
)
from pytest_queryguard.collector import QueryCollector
from pytest_queryguard.detectors import RepeatFinding, detect
from pytest_queryguard.events import StatementEvent
from pytest_queryguard.messages import make_finding

# the tests run the N+1s they ask about
pytestmark = pytest.mark.allow_nplusone

SERVERS = {
    "sqlite": "sqlite://",
    "postgresql": os.environ.get("QUERYGUARD_PG_URL"),
    "mysql": os.environ.get("QUERYGUARD_MYSQL_URL"),
}
KEYS = range(1, 7)


class Base(DeclarativeBase):
    pass


class Mapping(Base):  # raw_post below is not mapped
    __tablename__ = "raw_mapped"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[int] = mapped_column(unique=True)
    author_id: Mapped[int]
    title: Mapped[str] = mapped_column(String(20))


@pytest.fixture(params=list(SERVERS))
def db(request: pytest.FixtureRequest) -> Iterator[Connection]:
    url = SERVERS[request.param]
    if not url:
        pytest.skip(f"no {request.param} server")
    engine = create_engine(
        url, **({"poolclass": StaticPool} if "sqlite" in url else {})
    )
    columns = "id INT PRIMARY KEY, author_id INT, title VARCHAR(20), day INT, score INT"
    with engine.connect() as connection:
        # temporary: gone with the connection
        for statement in (
            f"CREATE TEMPORARY TABLE raw_post ({columns}, status VARCHAR(9))",
            "CREATE TEMPORARY TABLE raw_stat (author_id INT PRIMARY KEY, total INT)",
            "CREATE TEMPORARY TABLE raw_mapped (id INT PRIMARY KEY, author_id INT)",
        ):
            connection.execute(text(statement))
        rows = [
            {
                "id": n,
                "a": n % 6 + 1,
                "t": f"t{n}",
                "d": n * 7 % 31,
                "s": n * 5 % 17,
                "st": "live" if n % 3 else "draft",
            }
            for n in range(1, 40)
        ]
        connection.execute(
            text("INSERT INTO raw_post VALUES (:id, :a, :t, :d, :s, :st)"), rows
        )
        connection.execute(
            text("INSERT INTO raw_mapped VALUES (:v, :a)"),
            [{"v": key, "a": key % 3 + 1} for key in KEYS],
        )
        yield connection
        connection.rollback()
    engine.dispose()


def _advice(
    connection: Connection, sql: str, literal: bool = False
) -> tuple[str, dict[int, list[Any]]]:
    """The fix for a loop over the keys, and the rows each run gave. ``literal``:
    the key is written into the text."""
    found = {}
    with record_queries() as log:
        for key in KEYS:
            values = {"v": key, "w": key + 9} if ":w" in sql else {"v": key}
            if literal:
                result = connection.execute(text(sql.replace(":v", str(key))))
            else:
                result = connection.execute(text(sql), values)
            found[key] = [tuple(r) for r in result] if result.returns_rows else []
    (finding,) = detect(
        log._collector,
        relationship_threshold=2,
        repeat_threshold=5,
        write_loop_threshold=5,
    )
    message = make_finding(finding).message
    return message[message.index("  fix:") :], found


def _by_key(rows: Any) -> dict[int, list[Any]]:
    """Rows with the key in front, as the loop gave them."""
    found: dict[int, list[Any]] = {key: [] for key in KEYS}
    for key, *row in rows:
        found[key].append(tuple(row))
    return found


def _numbered(fix: str, columns: str, tables: str, limit: str) -> str:
    """The SQL of the advice with its gaps filled, as a reader fills them."""
    code = fix[fix.index("SELECT * FROM") : fix.index("\n       (rn <= 1")]
    code = " ".join(code.split())
    names = [c.split(".")[-1] for c in columns.split(", ")]
    code = code.replace("SELECT * FROM", f"SELECT {', '.join(names)} FROM", 1)
    code = code.replace("SELECT ...,", f"SELECT {columns},")
    code = code.replace("FROM ...", f"FROM {tables}")
    code = code.replace("IN (...)", f"IN ({', '.join(map(str, KEYS))})")
    return code.replace("rn <= 1", limit)


@pytest.mark.parametrize(
    ("end", "limit"),
    [
        ("ORDER BY p.day DESC LIMIT 1", "rn <= 1"),
        ("ORDER BY p.day DESC, p.id LIMIT 5", "rn <= 5"),
        ("ORDER BY p.author_id, p.day LIMIT 2", "rn <= 2"),  # as an index wants it
        ("ORDER BY p.day LIMIT 2 OFFSET 1", "rn > 1 AND rn <= 1 + 2"),
    ],
)
def test_the_first_rows_of_an_unknown_key(db: Connection, end: str, limit: str) -> None:
    fix, wanted = _advice(
        db, f"SELECT p.title, p.day FROM raw_post p WHERE p.author_id = :v {end}"
    )
    assert "func." not in fix
    assert "PARTITION BY p.author_id" in fix
    assert "If p.author_id is unique, WHERE p.author_id IN (...) is enough" in fix
    if "OFFSET" in end:
        assert "rn > offset AND rn <= offset + limit" in fix
        fix = fix.replace("rn > offset AND rn <= offset + limit", "rn <= 1", 1)
    sql = _numbered(fix, "p.author_id, p.title, p.day", "raw_post p", limit)
    assert _by_key(db.execute(text(sql))) == wanted


def test_a_name_in_quotes_keeps_them() -> None:
    from tests.test_advice import _message

    for quote in '"`':
        sql = "SELECT x FROM t WHERE 'order' = ? ORDER BY 'group' DESC LIMIT ?"
        message = _message(sql.replace("'", quote), [(i, 1) for i in range(6)])
        assert f"PARTITION BY {quote}order{quote}" in message
        assert f"ORDER BY {quote}group{quote} DESC)" in message


@pytest.mark.parametrize(
    "sql",
    [
        # a window function cannot use the name of a column of the result
        "SELECT p.score * 2 AS s FROM raw_post p WHERE p.author_id = :v ORDER BY s LIMIT 1",
        "SELECT p.score * 2 s FROM raw_post p WHERE p.author_id = :v ORDER BY s LIMIT 1",
        "SELECT p.day FROM raw_post p WHERE p.author_id = :v ORDER BY 1 LIMIT 1",
        "SELECT p.day FROM raw_post p WHERE p.author_id = :v ORDER BY abs(day) LIMIT 1",
    ],
)
def test_an_order_that_is_no_plain_column_is_not_copied(sql: str) -> None:
    fix, _ = _advice_on_sqlite(sql)
    assert "ORDER BY ...) AS rn" in fix


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT DISTINCT p.day FROM raw_post p WHERE p.author_id = :v ORDER BY p.day LIMIT 1",
        "SELECT title, row_number() OVER (ORDER BY day) FROM raw_post WHERE author_id = :v",
        (
            "SELECT t.title FROM (SELECT title FROM raw_post WHERE author_id = :v "
            "ORDER BY day LIMIT 1) t"
        ),
    ],
)
def test_no_in_list_where_it_would_change_the_rows(sql: str) -> None:
    fix, _ = _advice_on_sqlite(sql)
    assert "with every value" not in fix
    assert "row_number" not in fix


def test_a_row_that_is_locked_is_not_numbered() -> None:
    from tests.test_advice import _message

    sql = (
        "SELECT id FROM job WHERE queue = ? ORDER BY day LIMIT ? FOR UPDATE SKIP LOCKED"
    )
    message = _message(sql, [(i, 1) for i in range(6)])
    assert "row_number" not in message  # refused by PostgreSQL
    assert "with every value" not in message


def test_a_limit_without_an_order(db: Connection) -> None:
    fix, wanted = _advice(db, "SELECT title FROM raw_post WHERE author_id = :v LIMIT 1")
    assert "row_number" not in fix
    assert "leave out\n       the LIMIT, which counts the rows of one value" in fix
    rows = db.execute(
        text("SELECT author_id, title FROM raw_post WHERE author_id IN (1,2,3,4,5,6)")
    )
    found = _by_key(rows)
    assert all(row in found[key] for key, (row,) in wanted.items())


@pytest.mark.parametrize("column", ["id", "code"])
@pytest.mark.parametrize("end", ["LIMIT 1", "ORDER BY title LIMIT 1", ""])
def test_a_unique_key_keeps_the_simple_advice(column: str, end: str) -> None:
    from tests.test_advice import _message

    sql = f"SELECT title FROM raw_mapped WHERE {column} = ? {end}".strip()
    message = _message(sql, [(i,) for i in range(6)])
    assert f"here: WHERE {column} IN (...) with every value, then match" in message
    assert "row_number" not in message
    assert "leave out" not in message


@pytest.mark.parametrize("orm", ["sqlalchemy", "django"])
def test_a_known_key_says_what_n_is_for_other_limits(
    orm: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_advice import _message

    if orm == "django":  # not installed here; tests/django_project asks its models
        monkeypatch.setattr(keys, "repeats", lambda *args: True)
    model = "SELECT title FROM raw_mapped WHERE author_id = ? ORDER BY title LIMIT ?"
    message = _message(model, [(i, 5) for i in range(6)], orm)
    assert "n <= 5 for LIMIT 5" in message
    message = _message(f"{model} OFFSET ?", [(i, 5, 5) for i in range(6)], orm)
    assert "n > offset and n <= offset + limit" in message
    assert Mapping.__table__.name == "raw_mapped"


def _advice_on_sqlite(sql: str) -> tuple[str, dict[int, list[Any]]]:
    engine = create_engine("sqlite://", poolclass=StaticPool)
    with engine.connect() as connection:
        connection.execute(
            text(
                "CREATE TEMPORARY TABLE raw_post (id INT, author_id INT, "
                "title VARCHAR(9), day INT, score INT)"
            )
        )
        return _advice(connection, sql)


@pytest.mark.parametrize(
    ("columns", "end"),
    [
        ("status, COUNT(*)", "GROUP BY status"),
        ("SUM(score)", "GROUP BY status"),
        ("day, SUM(score)", "GROUP BY day ORDER BY SUM(score) DESC"),
        ("day, SUM(score)", "GROUP BY day HAVING SUM(score) > 3"),
        ("status, COUNT(*)", "GROUP BY status ORDER BY COUNT(*) DESC, status LIMIT 1"),
    ],
)
def test_a_group_of_each_key(db: Connection, columns: str, end: str) -> None:
    head = f"SELECT {columns} FROM raw_post WHERE author_id"
    fix, wanted = _advice(db, f"{head} = :v {end}")
    assert "add that column to the SELECT list and to GROUP BY" in fix
    assert ("without the LIMIT" in fix) is ("LIMIT" in end)
    sql = f"{head} IN (1,2,3,4,5,6) {end}".replace("SELECT ", "SELECT author_id, ")
    sql = sql.replace("GROUP BY ", "GROUP BY author_id, ").replace(" LIMIT 1", "")
    found = _by_key(db.execute(text(sql)))
    if "LIMIT" in end:
        found = {key: rows[:1] for key, rows in found.items()}
    assert {k: sorted(map(str, v)) for k, v in found.items()} == {
        k: sorted(map(str, v)) for k, v in wanted.items()
    }


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT author_id, COUNT(*) FROM raw_post WHERE author_id = :v GROUP BY author_id",
        "SELECT status, COUNT(*) FROM raw_post WHERE author_id > :v GROUP BY status",
        "SELECT author_id FROM raw_post GROUP BY author_id HAVING COUNT(*) > :v",
        "SELECT author_id, COUNT(*) FROM raw_post WHERE author_id = :v GROUP BY 1",
        # what differs between the runs is not the column of the equality
        (
            "SELECT author_id, COUNT(*) FROM raw_post WHERE status = 'live' "
            "AND day > :v GROUP BY author_id"
        ),
        (
            "SELECT author_id, COUNT(*) FROM raw_post WHERE status = 'live' "
            "GROUP BY author_id HAVING COUNT(*) > :v"
        ),
    ],
)
def test_no_column_to_add_to_the_groups(db: Connection, sql: str) -> None:
    fix, _ = _advice(db, sql)
    assert "to GROUP BY" not in fix


@pytest.mark.parametrize(
    "where", ["day > {0}", "day <= {0}", "day >= {0} AND day < {0} + 9"]
)
@pytest.mark.parametrize(
    "column", ["COUNT(*)", "SUM(score)", "MAX(score)", "COUNT(DISTINCT score)"]
)
def test_an_aggregate_of_each_range(db: Connection, column: str, where: str) -> None:
    if "AND" in where:
        where = "day >= :v AND day < :w"
    fix, wanted = _ranges(
        db, f"SELECT {column} FROM raw_post WHERE {where.format(':v')}"
    )
    assert "one query, one column for each" in fix
    (snippet,) = re.findall(r"select\(\*\(.*?ranges\)\)", fix, re.DOTALL)
    post = text("raw_post")
    from sqlalchemy import column as c

    ranges = [
        text(where.format(key).replace(":v", str(key)).replace(":w", str(key + 9)))
        for key in KEYS
    ]
    scope = {
        "select": select,
        "func": func,
        "case": case,
        "ranges": ranges,
        "Model": type("Model", (), {"value": c("score")}),
    }
    row = db.execute(eval(snippet, scope).select_from(post)).one()
    assert list(row) == wanted


def _ranges(connection: Connection, sql: str) -> tuple[str, list[Any]]:
    found = []
    with record_queries() as log:
        for key in KEYS:
            values = {"v": key, "w": key + 9} if ":w" in sql else {"v": key}
            found.append(connection.execute(text(sql), values).scalar())
    (finding,) = detect(log._collector, relationship_threshold=2, repeat_threshold=5)
    message = make_finding(finding).message
    return message[message.index("  fix:") :], found


def test_a_count_with_a_limit_is_capped(db: Connection) -> None:
    fix, wanted = _advice(
        db,
        "SELECT COUNT(*) FROM (SELECT 1 AS x FROM raw_post WHERE author_id = :v LIMIT 3) t",
    )
    assert "cap each count at the LIMIT" in fix
    grouped = db.execute(
        text("SELECT author_id, COUNT(*) FROM raw_post GROUP BY author_id")
    )
    assert {k: [(min(n, 3),)] for k, n in grouped} == wanted


def _stats(connection: Connection) -> list[Any]:
    sql = "SELECT author_id, total FROM raw_stat ORDER BY author_id"
    rows = [tuple(row) for row in connection.execute(text(sql))]
    connection.execute(text("DELETE FROM raw_stat"))
    return rows


def test_an_insert_from_a_select_stays_one_statement(db: Connection) -> None:
    sql = (
        "INSERT INTO raw_stat (author_id, total) SELECT author_id, SUM(score) "
        "FROM raw_post WHERE author_id {} GROUP BY author_id"
    )
    fix, _ = _advice(db, sql.format("= :v"))
    wanted = _stats(db)
    assert "add_all" not in fix
    assert "one INSERT ... SELECT for all the values: WHERE column IN (...)" in fix
    db.execute(text(sql.format("IN (1,2,3,4,5,6)")))
    assert _stats(db) == wanted


UPSERTS = {
    "mysql": "ON DUPLICATE KEY UPDATE total = total + 1",
    "other": "ON CONFLICT (author_id) DO UPDATE SET total = raw_stat.total + 1",
}


def test_an_upsert_is_sent_with_a_list_of_parameters(db: Connection) -> None:
    end = UPSERTS.get(db.dialect.name, UPSERTS["other"])
    sql = f"INSERT INTO raw_stat (author_id, total) VALUES (:v, 1) {end}"
    seed = text("INSERT INTO raw_stat (author_id, total) VALUES (2, 5)")
    db.execute(seed)
    fix, _ = _advice(db, sql)
    wanted = _stats(db)
    assert "add_all" not in fix
    (snippet,) = re.findall(r"session\.execute\(statement, \[.*\]\)", fix)
    db.execute(seed)
    snippet = snippet.replace("[{...}, {...}]", "rows")
    rows = [{"v": key} for key in KEYS]
    eval(snippet, {"session": db, "statement": text(sql), "rows": rows})
    assert _stats(db) == wanted


@pytest.mark.parametrize(
    "sql",
    [
        "REPLACE INTO t (a) VALUES (?)",
        "INSERT OR IGNORE INTO t (a) VALUES (?)",
        "INSERT IGNORE INTO t (a) VALUES (?)",
        "INSERT INTO t (a) VALUES (?) ON CONFLICT DO NOTHING",
        "INSERT INTO t (a) SELECT ? WHERE NOT EXISTS (SELECT 1 FROM t WHERE a = ?)",
        "MERGE INTO t USING s ON t.a = ? WHEN MATCHED THEN UPDATE SET b = ?",
    ],
)
def test_other_writes_than_a_plain_insert_get_no_add_all(sql: str) -> None:
    from pytest_queryguard.detectors import WriteLoopFinding
    from pytest_queryguard.sqltext import write_verb

    for orm, expected in (("sqlalchemy", "[{...}, {...}]"), ("django", "executemany")):
        finding = WriteLoopFinding(sql, write_verb(sql) or "", 6, None, orm=orm)
        message = make_finding(finding).message
        assert "add_all" not in message
        assert expected in message


def test_a_count_of_zero_has_no_group(db: Connection) -> None:
    sql = "SELECT COUNT(*) FROM raw_post WHERE author_id = :v AND status = 'draft'"
    fix, wanted = _advice(db, sql)
    assert "an item without rows has no group there: its count is 0" in fix
    grouped = db.execute(
        text(
            "SELECT author_id, COUNT(*) FROM raw_post WHERE status = 'draft' "
            "GROUP BY author_id"
        )
    )
    counts = {key: count for key, count in grouped}
    assert len(counts) < len(KEYS)
    assert {key: [(counts.get(key, 0),)] for key in KEYS} == wanted
    # a sum of nothing is NULL, not 0
    fix, _ = _advice(db, sql.replace("COUNT(*)", "SUM(score)"))
    assert "its count is 0" not in fix


def test_the_group_of_another_table_is_another_column(db: Connection) -> None:
    sql = (
        "SELECT p.id, COUNT(*) FROM raw_mapped m JOIN raw_post p "
        "ON p.author_id = m.author_id WHERE m.id {} GROUP BY p.id"
    )
    fix, wanted = _advice(db, sql.format("= :v"))
    assert "add that column to the SELECT list and to GROUP BY" in fix
    sql = sql.format("IN (1,2,3,4,5,6)").replace("SELECT ", "SELECT m.id, ")
    found = _by_key(db.execute(text(f"{sql}, m.id")))
    assert {k: sorted(v) for k, v in found.items()} == {
        k: sorted(v) for k, v in wanted.items()
    }


@pytest.mark.parametrize(
    "columns",
    [
        "COUNT(*), MAX(score)",
        "SUM(score), COUNT(DISTINCT score)",
        # the snippet has no 0 for an empty range
        "COALESCE(SUM(score), 0)",
        "ROUND(AVG(score), 1)",
        "CAST(SUM(score) AS CHAR)",
        "MAX(score) - MIN(score)",
        "SUM(score * 2)",
    ],
)
def test_no_range_snippet_that_leaves_something_out(
    db: Connection, columns: str
) -> None:
    sql = f"SELECT {columns} FROM raw_post WHERE day >= :v AND day < :w"
    fix, _ = _ranges(db, sql)
    assert "for condition in ranges" not in fix
    assert "grouped by the column" not in fix
    assert "one set of columns for each" in fix
    # followed on SQL, for columns of one argument
    inside = re.sub(
        r"\((DISTINCT )?(\*|score(?: \* 2)?)\)",
        lambda m: (
            f"({m[1] or ''}CASE WHEN day >= {{0}} AND day < {{0}} + 9 "
            f"THEN {'1' if m[2] == '*' else m[2]} END)"
        ),
        columns,
    )
    single = [db.execute(text(sql), {"v": k, "w": k + 9}).one() for k in KEYS]
    sets = ", ".join(inside.format(key) for key in KEYS)
    row = db.execute(text(f"SELECT {sets} FROM raw_post")).one()
    assert list(row) == [value for one in single for value in one]


@pytest.mark.parametrize("known", [True, False])
def test_a_unique_key_with_a_join_has_several_rows(db: Connection, known: bool) -> None:
    # raw_mapped.id is unique in the models, raw_stat.author_id only in the database
    table, key = ("raw_mapped", "m.id") if known else ("raw_stat", "m.author_id")
    if not known:
        rows = [{"v": value} for value in KEYS]
        db.execute(text("INSERT INTO raw_stat VALUES (:v, 1)"), rows)
    tables = f"{table} m JOIN raw_post p ON p.author_id = {key}"
    fix, wanted = _advice(
        db,
        f"SELECT p.title, p.day FROM {tables} WHERE {key} = :v ORDER BY p.day LIMIT 1",
    )
    assert "is enough" not in fix
    sql = _numbered(fix, f"{key}, p.title, p.day", tables, "rn <= 1")
    assert _by_key(db.execute(text(sql))) == wanted


@pytest.mark.parametrize(
    "order",
    ["k.offset", "k.'offset' DESC", "k.'limit', k.'fetch' DESC", "'limit' DESC"],
)
def test_an_order_by_a_column_named_as_a_keyword(db: Connection, order: str) -> None:
    quote = "`" if db.dialect.name == "mysql" else '"'
    order = order.replace("'", quote)
    names = [f"{quote}{name}{quote}" for name in ("offset", "limit", "fetch")]
    columns = " INT, ".join(["author_id", "id", *names])
    db.execute(text(f"CREATE TEMPORARY TABLE raw_word ({columns} INT)"))
    rows = [
        {"a": n % 6 + 1, "n": n, "o": n * 7 % 31, "l": n * 5 % 19, "f": n * 3 % 17}
        for n in range(1, 30)
    ]
    db.execute(text("INSERT INTO raw_word VALUES (:a, :n, :o, :l, :f)"), rows)
    fix, wanted = _advice(
        db,
        f"SELECT k.id FROM raw_word k WHERE k.author_id = :v ORDER BY {order} LIMIT 1",
    )
    assert f"ORDER BY {order}) AS rn" in fix
    assert "rn > offset" not in fix
    sql = _numbered(fix, "k.author_id, k.id", "raw_word k", "rn <= 1")
    assert _by_key(db.execute(text(sql))) == wanted


def test_a_bare_column_named_offset_is_no_offset() -> None:
    from tests.test_advice import _message

    sql = "SELECT id FROM word WHERE author_id = ? ORDER BY offset DESC LIMIT ?"
    message = _message(sql, [(i, 1) for i in range(6)])
    assert "ORDER BY offset DESC) AS rn" in message
    assert "rn > offset" not in message


def test_a_name_given_behind_a_from_in_the_select_list(db: Connection) -> None:
    if db.dialect.name == "sqlite":
        pytest.skip("no SUBSTRING(... FROM ...)")
    fix, _ = _advice(
        db,
        "SELECT SUBSTRING(p.title FROM 2) AS part FROM raw_post p "
        "WHERE p.author_id = :v ORDER BY part LIMIT 1",
    )
    assert "ORDER BY ...) AS rn" in fix


@pytest.mark.parametrize(
    "columns",
    [
        ":w + 0, SUM(score) FROM raw_post WHERE author_id = :v",  # one total
        "id, :w + 0 FROM raw_post WHERE id = :v",  # a value of each run
        "id, score FROM raw_post WHERE id = :v AND day < :w",
        "MAX(id), 7 FROM raw_post WHERE author_id = :v",
        "MIN(id), SUM(score) FROM raw_post WHERE author_id = :v",
    ],
)
def test_an_insert_from_a_select_that_no_in_list_can_carry(
    db: Connection, columns: str
) -> None:
    sql = f"INSERT INTO raw_stat (author_id, total) SELECT {columns}"
    fix, _ = _advice(db, sql)
    wanted = _stats(db)
    assert "IN (...)" not in fix
    (snippet,) = re.findall(r"session\.execute\(statement, \[.*\]\)", fix)
    rows = [{"v": key, "w": key + 9} for key in KEYS]
    snippet = snippet.replace("[{...}, {...}]", "rows")
    eval(snippet, {"session": db, "statement": text(sql), "rows": rows})
    assert _stats(db) == wanted
    assert wanted


def test_an_insert_of_the_rows_of_one_key_takes_an_in_list(db: Connection) -> None:
    sql = "INSERT INTO raw_stat (author_id, total) SELECT id, day FROM raw_post WHERE author_id {}"
    fix, _ = _advice(db, sql.format("= :v"))
    wanted = _stats(db)
    assert "WHERE column IN (...) in its" in fix
    db.execute(text(sql.format("IN (1,2,3,4,5,6)")))
    assert _stats(db) == wanted


def test_an_upsert_that_returns_rows_is_one_statement(db: Connection) -> None:
    if db.dialect.name == "mysql":
        pytest.skip("no RETURNING")
    sql = (
        "INSERT INTO raw_stat (author_id, total) VALUES (:v, 1) ON CONFLICT (author_id) "
        "DO UPDATE SET total = raw_stat.total + 1 RETURNING author_id"
    )
    fix, wanted = _advice(db, sql)
    assert "does not give the rows of RETURNING" in fix
    assert "in one statement, VALUES (...), (...)" in fix
    try:
        result = db.execute(text(sql), [{"v": key} for key in KEYS])
        assert len(result.all() if result.returns_rows else []) < len(KEYS)
    except DBAPIError:
        pass  # sqlite3 refuses it
    rows = db.execute(
        text(sql.replace("(:v, 1)", "(1,1),(2,1),(3,1),(4,1),(5,1),(6,1)"))
    )
    assert {row[0] for row in rows} == set(wanted)


@pytest.mark.parametrize(
    ("rest", "expected"),
    [
        ("VALUES (:v, 1) {upsert}", "with a list of"),
        (
            "SELECT id, day FROM raw_post WHERE id = :v",
            "one INSERT ... SELECT for all the values",
        ),
    ],
)
def test_the_growth_check_gives_the_same_fix(
    db: Connection, rest: str, expected: str
) -> None:
    end = UPSERTS.get(db.dialect.name, UPSERTS["other"])
    sql = f"INSERT INTO raw_stat (author_id, total) {rest.format(upsert=end)}"
    first = itertools.count(1)

    def write(size: int) -> None:
        for _ in range(size):
            db.execute(text(sql), {"v": next(first)})

    with pytest.raises(QueryBudgetExceeded) as failure:
        assert_queries_do_not_grow(write, sizes=(1, 3))
    assert expected in str(failure.value)
    assert "add_all" not in str(failure.value)


KEEP = "(the key is {}: keep the other conditions of the WHERE)"


@pytest.mark.parametrize("literal", [False, True])
@pytest.mark.parametrize(
    "where",
    [
        "p.author_id = :v AND p.status = 'live'",
        "p.status = 'live' AND p.day > 3 AND p.author_id = :v",
        "(p.author_id = :v AND p.score IS NOT NULL AND p.title LIKE 't%')",
    ],
)
@pytest.mark.parametrize("end", ["", "ORDER BY p.day DESC LIMIT 1", "LIMIT 40"])
def test_the_key_among_several_conditions(
    db: Connection, where: str, end: str, literal: bool
) -> None:
    sql = f"SELECT p.title, p.day FROM raw_post p WHERE {where} {end}".strip()
    fix, wanted = _advice(db, sql, literal)
    assert KEEP.format("p.author_id") in fix
    assert "live" not in fix
    many = where.replace("= :v", "IN (1,2,3,4,5,6)")
    if "ORDER" in end:
        code = _numbered(fix, "p.author_id, p.title, p.day", "raw_post p", "rn <= 1")
        code = code.replace("p.author_id IN (1, 2, 3, 4, 5, 6)", many)
        assert code.count("IN (") == 1
    else:
        assert "WHERE p.author_id IN (...) with every value" in fix
        code = f"SELECT p.author_id, p.title, p.day FROM raw_post p WHERE {many}"
    found = _by_key(db.execute(text(code)))
    assert {k: sorted(v) for k, v in found.items()} == {
        k: sorted(v) for k, v in wanted.items()
    }
    assert any(wanted.values())


@pytest.mark.parametrize("column", ["COUNT(*)", "COALESCE(SUM(score), 0)"])
def test_the_key_of_an_aggregate_among_several_conditions(
    db: Connection, column: str
) -> None:
    where = "author_id = :v AND status = 'live'"
    fix, wanted = _advice(db, f"SELECT {column} FROM raw_post WHERE {where}")
    assert KEEP.format("author_id") in fix
    rows = db.execute(
        text(
            f"SELECT author_id, {column} FROM raw_post WHERE status = 'live' "
            "GROUP BY author_id"
        )
    )
    found = {key: [(value,)] for key, value in rows}
    assert {key: found.get(key, [(0,)]) for key in KEYS} == wanted


@pytest.mark.parametrize(
    ("sql", "general"),
    [
        # another value differs than that of the only condition
        ("SELECT p.id FROM p JOIN u ON u.id = {} WHERE p.status = 'live'", True),
        ("SELECT p.id FROM p JOIN u ON u.id = {} AND u.a = 1 WHERE p.b = 2", True),
        ("SELECT {} AS n, p.id FROM p WHERE p.author_id = 7", True),
        ("SELECT s, SUM(x) FROM p JOIN u ON u.id = {} WHERE k = 1 GROUP BY s", True),
        ("SELECT s, SUM(x) FROM p WHERE k = 1 GROUP BY s HAVING SUM(x) > {}", True),
        # two differ
        ("SELECT p.id FROM p WHERE p.a = {} AND p.b = {}", True),
        ("SELECT p.id FROM p WHERE p.a = {} AND p.b > {}", True),
        # not a plain list of conditions
        ("SELECT p.id FROM p WHERE p.a = {} AND p.b = 1 OR p.c = 2", True),
        ("SELECT p.id FROM p WHERE p.a = {} AND NOT (p.b = 1)", True),
        ("SELECT p.id FROM p WHERE p.a = {} AND f(p.b) = 1", True),
        ("SELECT p.id FROM p WHERE p.a = {} AND p.b = 1 AND p.a = 5", True),
        ("SELECT p.id FROM p WHERE p.a > {} AND p.b = 1", True),
        ("SELECT t.id FROM (SELECT id FROM p WHERE a = {} AND b = 1) t", True),
        ("SELECT p.id FROM p WHERE p.a = {} AND p.b = 1", False),
        ("SELECT p.id FROM p WHERE p.b = 1 AND p.a = {}", False),
    ],
)
@pytest.mark.parametrize("style", ["?", "%s", ":", "%(", "$", "literal"])
def test_the_key_is_the_column_whose_value_differs(
    sql: str, general: bool, style: str
) -> None:
    count = sql.count("{}")
    binds = {
        "?": ["?"] * 2,
        "%s": ["%s"] * 2,
        ":": [":a", ":b"],
        "%(": ["%(a)s", "%(b)s"],
        "$": ["$1", "$2"],
    }
    runs: list[tuple[str, object]] = []
    for i in range(6100, 6106):
        if style == "literal":
            runs.append((sql.format(i, i), ()))
        elif style in ":%(":
            runs.append((sql.format(*binds[style]), {"a": i, "b": i}))
        else:
            runs.append((sql.format(*binds[style]), (i, i)[:count]))
    message = _of_runs(runs)
    assert ("the key is p.a: keep" in message) is not general
    if general:
        assert "with every value" not in message
        assert "to GROUP BY" not in message
    assert "610" not in message


def _of_runs(runs: list[tuple[str, object]]) -> str:
    collector = QueryCollector()
    collector.statements.extend(
        StatementEvent(sql, None, None, parameters=parameters)
        for sql, parameters in runs
    )
    (found,) = detect(collector, relationship_threshold=2, repeat_threshold=5)
    finding = make_finding(found)
    assert "changing" not in repr(found)
    assert "changing" not in repr(finding)
    return finding.message


def test_the_values_of_the_runs() -> None:
    def key(sql: str, *parameters: object) -> bool:
        return "the key is a:" in _of_runs([(sql, p) for p in parameters])

    sql = "SELECT id FROM t WHERE a = ? AND b = ?"
    assert key(sql, *[(i % 2, "x") for i in range(6)])  # a value that comes again
    assert not key(sql, *[(i, "x") for i in range(5)], (5, "y"))
    assert not key(sql, *[(i,) for i in range(6)])  # a parameter is missing
    assert not key(sql, *[None] * 6)  # not kept, as for executemany()
    named = "SELECT id FROM t WHERE a = :v AND b = :v"
    assert not key(named, *[{"v": i} for i in range(6)])  # one value, two places
    assert not key("SELECT id /* ? */ FROM t WHERE a = ? AND b = ?", *[(1, 2)] * 6)
    assert key("SELECT 'a = ?' FROM t WHERE a=? AND b=?", *[(i, 1) for i in range(6)])

    class Bad:
        def __repr__(self) -> str:
            raise ValueError

    assert not key(sql, *[(i, Bad()) for i in range(6)])


def test_the_names_in_quotes_among_several_conditions() -> None:
    for quote in '"`':
        sql = (
            "SELECT x FROM t WHERE 't'.'a' = ? AND 't'.'b' = ? ORDER BY 't'.'d' LIMIT ?"
        )
        runs = [(sql.replace("'", quote), (i, 1, 1)) for i in range(6)]
        message = _of_runs(runs)
        assert f"PARTITION BY {quote}t{quote}.{quote}a{quote}" in message
        assert KEEP.format("t.a") in message


def test_a_locked_or_distinct_row_names_no_key() -> None:
    for sql in (
        "SELECT id FROM t WHERE a = ? AND b = ? ORDER BY d LIMIT ? FOR UPDATE",
        "SELECT DISTINCT d FROM t WHERE a = ? AND b = ? ORDER BY d LIMIT ?",
    ):
        message = _of_runs([(sql, (i, 1, 1)) for i in range(6)])
        assert "the key is" not in message
        assert "row_number" not in message


def test_the_first_rows_of_a_mapped_key_among_several_conditions() -> None:
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(
            Mapping(code=n, author_id=n % 6 + 1, title=f"{n * 7 % 31:02}")
            for n in range(1, 40)
        )
        session.commit()
        query = select(Mapping).where(Mapping.code > 9).order_by(Mapping.title.desc())
        with record_queries() as log:
            wanted = {
                key: session.scalars(query.where(Mapping.author_id == key).limit(1))
                .one()
                .id
                for key in KEYS
            }
        (finding,) = detect(
            log._collector, relationship_threshold=2, repeat_threshold=5
        )
        fix = make_finding(finding).message
        assert KEEP.format("raw_mapped.author_id") in fix
        code = fix[fix.index("n = func.") : fix.index("\n       (")]
        code = textwrap.dedent(" " * 7 + code)
        code = code.replace("Model.key", "Model.author_id").replace(
            "Model.day", "Model.title"
        )
        code = code.replace(".in_(keys)", ".in_(keys), Model.code > 9")
        scope: dict[str, Any] = {
            "func": func,
            "select": select,
            "aliased": aliased,
            "Model": Mapping,
            "keys": KEYS,
            "session": session,
        }
        exec(code, scope)  # noqa: S102  # the code under test
        assert {row.author_id: row.id for row in scope["rows"]} == wanted


def test_only_the_text_of_the_fix_depends_on_the_runs() -> None:
    collector = QueryCollector()
    sql = "SELECT id FROM t WHERE a = ? AND b = ?"
    collector.statements.extend(
        StatementEvent(sql, None, None, parameters=(6100 + i, "secret"))
        for i in range(6)
    )
    (found,) = detect(collector, relationship_threshold=2, repeat_threshold=5)
    assert isinstance(found, RepeatFinding)
    assert found.changing == ("a",)
    unknown = dataclasses.replace(found, changing=None)
    assert found == unknown
    known, general = make_finding(found), make_finding(unknown)
    assert known.message.startswith(general.message)
    assert dataclasses.replace(known, message="") == dataclasses.replace(
        general, message=""
    )
    assert "secret" not in repr(known) + known.message + repr(found)
    assert "610" not in repr(known) + known.message + repr(found)


@pytest.mark.parametrize("columns", ["SUM(CASE WHEN a = ? THEN x END)", "SUM(x * ?)"])
def test_a_value_of_the_select_list_is_no_range(columns: str) -> None:
    sql = f"SELECT {columns} FROM t WHERE day > ?"
    assert "all the ranges" not in _of_runs([(sql, (i, 1)) for i in range(6)])
    assert "all the ranges" in _of_runs([(sql, (1, i)) for i in range(6)])
    # one event, as in the growth check: which value differs is not known
    collector = QueryCollector()
    collector.statements.extend(StatementEvent(sql, None, None) for _ in range(6))
    (found,) = detect(collector, relationship_threshold=2, repeat_threshold=5)
    assert "all the ranges" not in make_finding(found).message


@pytest.mark.parametrize("top", ["TOP 1", "TOP (1)", "TOP ?", "DISTINCT TOP (?)"])
@pytest.mark.parametrize("where", ["t.a = ?", "t.a = ? AND t.b = ?"])
def test_the_top_rows_of_a_key_get_no_in_list(top: str, where: str) -> None:
    sql = f"SELECT {top} t.id FROM t WHERE {where} ORDER BY t.d DESC"
    first = (1,) * top.count("?")
    rest = (1,) * (where.count("?") - 1)
    message = _of_runs([(sql, (*first, i, *rest)) for i in range(6)])
    assert "t.a" not in message[message.index("fix:") :]
    # a column with that name is no limit
    message = _of_runs(
        [(f"SELECT top FROM t WHERE {where}", (i, *rest)) for i in range(6)]
    )
    assert "WHERE t.a IN (...)" in message
