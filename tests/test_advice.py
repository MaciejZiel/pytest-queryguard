"""The fix a finding suggests fits what the loop did (from realistic suites)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any, ClassVar

import pytest
from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Interval,
    LargeBinary,
    MetaData,
    Numeric,
    String,
    Table,
    Time,
    UniqueConstraint,
    Uuid,
    and_,
    bindparam,
    case,
    create_engine,
    desc,
    func,
    literal_column,
    select,
    text,
    update,
)
from sqlalchemy.dialects import registry
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    aliased,
    joinedload,
    mapped_column,
    relationship,
    selectin_polymorphic,
    selectinload,
)
from sqlalchemy.pool import StaticPool

from pytest_queryguard import QueryLog, record_queries
from pytest_queryguard.collector import QueryCollector
from pytest_queryguard.detectors import (
    RelationshipFinding,
    RepeatFinding,
    detect,
)
from pytest_queryguard.events import (
    ORM_DJANGO,
    CallSite,
    ParentLoad,
    RelationshipLoadEvent,
    StatementEvent,
)
from pytest_queryguard.keys import set_by_update
from pytest_queryguard.messages import make_finding

# the tests run the N+1s they ask about
pytestmark = pytest.mark.allow_nplusone

SITE = CallSite(filename="app.py", lineno=1, function="f")


class Base(DeclarativeBase):
    pass


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    created: Mapped[int]
    user_id: Mapped[int] = mapped_column(default=0)


class Node(Base):
    __tablename__ = "node"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("node.id"))
    parent: Mapped[Node | None] = relationship(
        back_populates="children", remote_side=[id]
    )
    children: Mapped[list[Node]] = relationship(back_populates="parent")


class Badge(Base):
    __tablename__ = "badge"

    code: Mapped[int] = mapped_column(primary_key=True)
    text: Mapped[str] = mapped_column(default="old")


class Seat(Base):
    __tablename__ = "seat"

    row: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[int] = mapped_column(primary_key=True)


class Page(Base):
    __tablename__ = "page"
    __table_args__ = (
        UniqueConstraint("path"),
        Index("page_code", "code", unique=True, sqlite_where=text("code > 0")),
        UniqueConstraint("site", "number"),
        Index("page_author", "author", text("number DESC"), unique=True),
        Index("page_editor", desc("editor"), unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(unique=True)
    path: Mapped[str]
    code: Mapped[int]
    site: Mapped[int]
    number: Mapped[int]
    author: Mapped[int]
    editor: Mapped[int]


class Desk(Base):
    __tablename__ = "desk"

    id: Mapped[int] = mapped_column(primary_key=True)


class Worker(Base):
    __tablename__ = "worker"
    __mapper_args__: ClassVar[dict[str, Any]] = {
        "polymorphic_on": "type",
        "polymorphic_identity": "worker",
    }

    id: Mapped[int] = mapped_column(primary_key=True)
    type: Mapped[str]


class Engineer(Worker):  # a table of its own
    __tablename__ = "engineer"
    __mapper_args__: ClassVar[dict[str, Any]] = {"polymorphic_identity": "engineer"}

    id: Mapped[int] = mapped_column(ForeignKey("worker.id"), primary_key=True)
    desk_id: Mapped[int | None] = mapped_column(ForeignKey("desk.id"))
    desk: Mapped[Desk | None] = relationship()
    tools: Mapped[list[Tool]] = relationship(foreign_keys="Tool.engineer_id")


class Lead(Engineer):
    __mapper_args__: ClassVar[dict[str, Any]] = {"polymorphic_identity": "lead"}


class Clerk(Worker):  # in the table of Worker
    __mapper_args__: ClassVar[dict[str, Any]] = {"polymorphic_identity": "clerk"}

    clerk_desk_id: Mapped[int | None] = mapped_column(ForeignKey("desk.id"))
    desk: Mapped[Desk | None] = relationship()
    tools: Mapped[list[Tool]] = relationship(foreign_keys="Tool.clerk_id")


class Tool(Base):
    __tablename__ = "tool"

    id: Mapped[int] = mapped_column(primary_key=True)
    engineer_id: Mapped[int | None] = mapped_column(ForeignKey("engineer.id"))
    clerk_id: Mapped[int | None] = mapped_column(ForeignKey("worker.id"))


NO_SYNC = {"synchronize_session": False}
MODELS = {"Order": Order, "Node": Node}


def _message(sql: str, params: list[object], orm: str = "sqlalchemy") -> str:
    collector = QueryCollector()
    collector.statements.extend(
        StatementEvent(sql, SITE, None, parameters=p, orm=orm) for p in params
    )
    (found,) = detect(collector, relationship_threshold=2, repeat_threshold=5)
    assert isinstance(found, RepeatFinding)
    return make_finding(found).message


@pytest.mark.parametrize("orm", ["sqlalchemy", ORM_DJANGO])
def test_the_same_question_is_asked_once_not_with_in(orm: str) -> None:
    # Config.value_of("vat") for each line of an invoice
    sql = "SELECT value FROM setting WHERE key = ?"
    message = _message(sql, [("vat",)] * 6, orm)
    assert "ran 6 times with the same parameters" in message
    assert "run it once, before the loop" in message
    assert "IN (" not in message
    assert "__in" not in message


def test_other_parameters_are_not_called_the_same() -> None:
    sql = "SELECT value FROM setting WHERE key = ?"
    message = _message(sql, [("vat",)] * 5 + [("currency",)])
    assert "same parameters" not in message
    assert "WHERE key IN (...)" in message


def test_unknown_parameters_are_not_called_the_same() -> None:
    message = _message("SELECT value FROM setting WHERE key = ?", [None] * 6)
    assert "same parameters" not in message


DAYS: list[object] = [(f"2026-01-0{i}", f"2026-01-0{i + 1}") for i in range(1, 7)]
RANGE_COUNT = "SELECT count(*) FROM orders WHERE created >= ? AND created < ?"


def test_a_count_per_range_is_counted_in_one_query() -> None:
    message = _message(RANGE_COUNT, DAYS)
    (snippet,) = re.findall(r"select\(\*\(.*\)\)", message)
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(Order(created=day) for day in (1, 1, 2, 5))
        session.commit()
        ranges = [Order.created < 2, Order.created >= 2, Order.created > 9]
        scope = {"select": select, "func": func, "case": case, "ranges": ranges}
        assert session.execute(eval(snippet, scope)).one() == (2, 2, 0)
    assert "filter=Q(...))" in _message(
        'SELECT COUNT(*) AS "__count" FROM "o" '
        'WHERE ("o"."day" >= %s AND "o"."day" < %s)',
        DAYS,
        ORM_DJANGO,
    )


@pytest.mark.parametrize(
    ("column", "function"),
    [
        ("sum(total)", "func.sum(case((condition, Model.value)))"),
        ("count(paid_at)", "func.count(case((condition, Model.value)))"),
        (
            "count(DISTINCT user_id)",
            "func.count(case((condition, Model.value)).distinct())",
        ),
    ],
)
def test_another_aggregate_of_each_range(column: str, function: str) -> None:
    sql = f"SELECT {column} FROM orders WHERE a >= ? AND a < ?"
    assert function in _message(sql, [(i, i + 1) for i in range(6)])


@pytest.mark.parametrize(
    "sql",
    [
        # with a key it is one number per key, whatever stands beside it
        "SELECT count(*) FROM orders WHERE user_id = ? AND created >= ?",
        "SELECT count(*) FROM orders WHERE user_id = CAST(? AS INTEGER) AND a > ?",
        "SELECT count(*) FROM orders WHERE a >= ? AND a < ? AND user_id = ?",
        "SELECT count(*) FROM orders WHERE tags @> ? AND data ->> ? IS NULL",
        "SELECT count(*) FROM orders WHERE state <> ? AND kind <> ?",
        "SELECT count(*) FROM o JOIN u ON u.id = ? WHERE o.a >= ? AND o.a < ?",
        "SELECT count(*) FROM orders WHERE a >= ? AND b < ?",
    ],
)
def test_other_aggregates_keep_the_general_advice(sql: str) -> None:
    params: list[object] = [(i, i + 1, i + 2)[: sql.count("?")] for i in range(6)]
    assert "Child.parent_id" in _message(sql, params)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM o WHERE created > ? ORDER BY created LIMIT ?",
        "SELECT id FROM o WHERE user_id = ? AND created > ? ORDER BY created LIMIT ?",
    ],
)
def test_no_advice_to_ignore_what_may_be_a_loop(sql: str) -> None:
    params: list[object] = [(i, f"d{i}", 5)[-sql.count("?") :] for i in range(6)]
    assert "ignore(" not in _message(sql, params)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT nextval('order_seq')  WHERE 1 = ?",
        "SELECT NEXT VALUE FOR order_seq WHERE 1 = ?",
        "SELECT order_seq.NEXTVAL FROM dual WHERE 1 = ?",
        "SELECT LAST_INSERT_ID() WHERE 1 = ?",
        "SELECT @@IDENTITY WHERE 1 = ?",
        "SELECT id FROM t WHERE a = ? ORDER BY random() LIMIT 1",
        "SELECT id FROM t WHERE a = ? AND due < now()",
        "SELECT id FROM t WHERE a = ? AND due < CURRENT_TIMESTAMP",
        'SELECT "my_token" (?)',
        "SELECT id FROM jobs WHERE state = ? LIMIT 1 FOR UPDATE SKIP LOCKED",
    ],
)
def test_what_answers_anew_each_time_is_not_run_once(sql: str) -> None:
    message = _message(sql, [("new",)] * 6)
    assert "run it once" not in message
    assert "reuse" not in message


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT v FROM t WHERE a = ? AND (b IN (1, 2) OR NOT (c IS NULL))",
        "SELECT count(*) FROM t WHERE a = ?",
        "SELECT v FROM t WHERE EXISTS (SELECT 1 FROM u WHERE u.id = ?)",
    ],
)
def test_the_same_question_without_functions_is_asked_once(sql: str) -> None:
    assert "run it once" in _message(sql, [("new",)] * 6)


def test_a_parameter_without_a_repr_keeps_the_finding() -> None:
    class Odd:
        def __repr__(self) -> str:
            raise RuntimeError("no session")

    sql = "SELECT v FROM t WHERE a = ?"
    assert "ran 6 times" in _message(sql, [(Odd(),)] * 6)


def test_a_django_lookup_by_another_column_names_it() -> None:
    sql = 'SELECT "p"."id" FROM "p" WHERE "p"."title" = %s LIMIT 21'
    message = _message(sql, [(str(i),) for i in range(6)], ORM_DJANGO)
    assert "here the key is p.title" in message


def _relationship(collector: QueryCollector) -> str:
    (found,) = detect(collector, relationship_threshold=2, repeat_threshold=5)
    assert isinstance(found, RelationshipFinding)
    return make_finding(found).message


@pytest.mark.parametrize("name", ["children", "parent"])
def test_a_walk_through_a_tree_loads_every_level(name: str) -> None:
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        node = None
        for i in range(1, 6):
            session.add(node := Node(id=i, parent=node))
        session.commit()
    first = 1 if name == "children" else 5

    def walk(node: Node | None) -> int:
        if node is None:
            return 0
        step = getattr(node, name)
        return 1 + sum(map(walk, step if isinstance(step, list) else [step]))

    with Session(engine) as session, record_queries() as log:
        assert walk(session.scalar(select(Node).where(Node.id == first))) == 5
    message = _relationship(log._collector)
    (snippet,) = re.findall(r"selectinload\([\w.]+, recursion_depth=-1\)", message)
    option = eval(snippet, {"selectinload": selectinload, "Node": Node})
    with Session(engine) as session, record_queries() as log:
        query = select(Node).where(Node.id == first).options(option)
        assert walk(session.scalar(query)) == 5
    lazy = [x for x in log._collector.relationship_loads if x.parent_key is not None]
    assert lazy == []


@pytest.mark.parametrize("orm", ["sqlalchemy", ORM_DJANGO])
def test_a_cycle_through_other_models_is_no_tree(orm: str) -> None:
    # user.posts -> post.comments -> comment.author.posts
    path = (("User.posts", False), ("Post.comments", False), ("Comment.author", True))
    collector = QueryCollector()
    collector.relationship_loads.extend(
        RelationshipLoadEvent(
            "User.posts", i, SITE, parent=ParentLoad(SITE, "User", path), orm=orm
        )
        for i in range(6)
    )
    message = _relationship(collector)
    assert "recursion_depth" not in message
    assert "tree" not in message
    assert "posts__posts" not in message


def test_a_flat_read_of_a_tree_relation_keeps_the_usual_option() -> None:
    collector = QueryCollector()
    collector.relationship_loads.extend(
        RelationshipLoadEvent("Node.children", i, SITE) for i in range(6)
    )
    assert "recursion_depth" not in _relationship(collector)


# Findings of real loops, whose suggested code answers the same


@pytest.fixture
def orders() -> Iterator[Session]:
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(
            Order(user_id=user, created=day)
            for user in range(1, 7)
            for day in range(user + 2)
        )
        session.commit()
    with Session(engine) as session:
        yield session


def _loop_message(log: QueryLog) -> str:
    (found,) = detect(log._collector, relationship_threshold=2, repeat_threshold=5)
    return make_finding(found).message


def test_an_aggregate_with_a_parameter_in_a_join_is_not_run_once(
    orders: Session,
) -> None:
    other = aliased(Order)
    with record_queries() as log:
        wanted = {
            user: orders.scalar(
                select(func.count())
                .select_from(Order)
                .join(other, and_(other.id == Order.id, other.user_id == user))
            )
            for user in range(1, 7)
        }
    message = _loop_message(log)
    assert "run it once" not in message
    assert "reuse" not in message
    snippet = "".join(
        re.findall(r"select\(Child.*\)|\.group_by\(Child\.\w+\)", message)
    )
    snippet = snippet.replace("Child.parent_id", "Order.user_id")
    rows = orders.execute(eval(snippet, {"select": select, "func": func, **MODELS}))
    assert {user: count for user, count in rows} == wanted


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT count(*) FROM o GROUP BY o.user_id HAVING o.user_id = ?",
        "SELECT sum(o.x) FROM o JOIN u ON u.id = o.u_id AND u.id = %(id)s",
        "SELECT max(x) FROM report($1)",
    ],
)
def test_an_aggregate_with_a_parameter_is_not_the_whole_table(sql: str) -> None:
    assert "run it once" not in _message(sql, [(i,) for i in range(6)])


def test_an_aggregate_of_the_whole_table_is_run_once() -> None:
    message = _message("SELECT count(*) AS count_1 FROM orders", [None] * 6)
    assert "same aggregate over the whole table: run it once" in message


def test_the_first_rows_of_each_key_are_numbered_not_fetched_with_in(
    orders: Session,
) -> None:
    keys = range(1, 7)
    with record_queries() as log:
        wanted = {
            key: orders.scalars(
                select(Order)
                .where(Order.user_id == key)
                .order_by(Order.created.desc())
                .limit(2)
            ).all()
            for key in keys
        }
    message = _loop_message(log)
    assert "IN (...)" not in message
    code = message[message.index("n = func") : message.index("\n       (here the key")]
    code = "\n".join(line.strip() for line in code.splitlines())
    code = code.replace("Model.key", "Order.user_id").replace(
        "Model.day", "Order.created"
    )
    scope = {
        "func": func,
        "select": lambda *a: select(*a),
        "aliased": aliased,
        "Model": Order,
        "keys": keys,
        "Order": Order,
        "session": orders,
    }
    exec(code.replace("== 1", "<= 2"), scope)  # noqa: S102  # the code under test
    orders.expunge_all()
    found: dict[int, list[int]] = {}
    for order in scope["rows"]:
        found.setdefault(order.user_id, []).append(order.created)
    assert found == {key: [o.created for o in rows] for key, rows in wanted.items()}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM t WHERE t.a = ? LIMIT ?",  # any row of the key
        "SELECT id FROM t WHERE t.a = ? ORDER BY t.b",  # all of them
        "SELECT id FROM t WHERE t.a > ? ORDER BY t.b LIMIT ?",  # not of a key
        'SELECT id FROM t WHERE "t"."id" = ? ORDER BY "t"."id" ASC LIMIT ?',  # its row
        "SELECT id FROM t WHERE t.a = ? OR t.b = ? ORDER BY t.b LIMIT ?",
    ],
)
def test_other_lookups_keep_the_general_fix(sql: str) -> None:
    params: list[object] = [(i, 1, 1)[: sql.count("?")] for i in range(6)]
    message = _message(sql, params)
    assert "WHERE id IN (...)" in message
    assert "row_number" not in message


@pytest.mark.parametrize(
    "end",
    [
        "LIMIT ? OFFSET ?",
        "OFFSET ? ROWS FETCH NEXT ? ROWS ONLY",
        "FETCH FIRST ? ROW ONLY",
    ],
)
def test_the_first_rows_are_known_by_every_spelling_of_a_limit(end: str) -> None:
    sql = f"SELECT id FROM orders WHERE user_id = ? ORDER BY created DESC {end}"
    params: list[object] = [(i, 1, 0)[: sql.count("?")] for i in range(6)]
    message = _message(sql, params)
    assert "row_number()" in message
    assert "here the key is user_id" in message


@pytest.mark.parametrize(
    ("column", "rows"),
    [
        ("page.id", False),
        ("page.slug", False),
        ("page.path", False),
        ("page.code", False),
        ("page.site", True),  # unique only together with the number
        ("page.author", True),  # unique only together with an expression
        ("page.editor", False),
        ("seat.row", True),
        ("other.site", False),  # no model: unknown
        ("page.other", False),
    ],
)
def test_only_a_key_of_several_rows_has_its_rows_numbered(
    column: str, rows: bool
) -> None:
    table = column.partition(".")[0]
    sql = f"SELECT x FROM {table} WHERE {column} = ? ORDER BY {table}.number LIMIT ?"
    message = _message(sql, [(i, 1) for i in range(6)])
    assert ("partition_by=" in message) is rows
    assert (f"WHERE {column} IN (...)" in message) is not rows


@pytest.mark.parametrize(
    ("tables", "column", "rows"),
    [
        ("page AS page_1", "page_1.site", True),
        ("page AS page_1", "page_1.slug", False),
        ('"page" AS "p"', '"p"."site"', True),
        ("page p", "p.site", True),
        ("main.page AS p", "p.site", True),
        ("other AS o JOIN page AS p ON p.id = o.id", "p.site", True),
        ("other AS o JOIN page AS p ON p.id = o.id", "o.site", False),
        # the alias, not the table that has that name
        ("other AS page", "page.site", False),
        ("(SELECT * FROM page) AS p", "p.site", False),
    ],
)
def test_the_table_of_an_alias_is_found(tables: str, column: str, rows: bool) -> None:
    sql = f"SELECT x FROM {tables} WHERE {column} = ? ORDER BY day LIMIT ?"
    assert ("partition_by=" in _message(sql, [(i, 1) for i in range(6)])) is rows


@pytest.mark.parametrize(
    "bind",
    ["$1::INTEGER", "%s::VARCHAR", "%(a_1)s::TIMESTAMP WITH TIME ZONE", "%(a_1)s"],
)
def test_the_key_is_known_behind_a_cast_of_the_parameter(bind: str) -> None:
    # SQLAlchemy writes the cast for asyncpg, psycopg and pg8000
    sql = f"SELECT x FROM page WHERE page.{{}} = {bind} ORDER BY day LIMIT 1"
    params = [(i,) for i in range(6)]
    assert "row_number()" in _message(sql.format("site"), params)
    lookup = _message(sql.format("slug").partition(" ORDER")[0], params)
    assert "WHERE page.slug IN (...) with every value" in lookup


def test_the_first_row_of_a_key_is_numbered_for_an_aliased_class(
    orders: Session,
) -> None:
    other = aliased(Order)
    with record_queries() as log:
        for key in range(1, 7):
            query = select(other).where(other.user_id == key)
            orders.scalars(query.order_by(other.created.desc()).limit(1)).all()
    assert "row_number()" in _loop_message(log)


def test_a_table_of_that_name_without_the_column_is_another_one() -> None:
    class Other(DeclarativeBase):
        pass

    class Elsewhere(Other):  # another database
        __tablename__ = "seat"

        id: Mapped[int] = mapped_column(primary_key=True)

    sql = "SELECT x FROM seat WHERE seat.row = ? ORDER BY seat.number LIMIT ?"
    assert "row_number()" in _message(sql, [(i, 1) for i in range(6)])
    assert Elsewhere.__table__.name == "seat"


@pytest.mark.parametrize("function", ["coalesce(sum(orders.id), ?)", "sum(orders.id)"])
def test_a_constant_does_not_make_another_question(function: str) -> None:
    # Core writes the 0 of coalesce(total, 0) as a parameter, the same each time
    params: tuple[object, ...] = (0,) if "?" in function else ()
    for sql in (
        f"SELECT count(*) + {function} FROM orders",
        "SELECT sum(coalesce(orders.id, ?)) FROM orders"
        if params
        else "SELECT sum(orders.id)::numeric FROM orders",
    ):
        message = _message(sql, [params] * 6)
        assert "run it once" in message
        assert "parent_id" not in message


@pytest.mark.parametrize(
    ("column", "once"),
    [
        ("coalesce(sum(o.total), ?)", True),
        ("CAST(round(avg(o.total), ?) AS INTEGER)", True),
        ("lower(o.name)", True),
        # these may answer anew
        ("coalesce(nextval('s'), ?)", False),
        ("random()", False),
        ("my_coalesce(o.total, ?)", False),
    ],
)
def test_a_function_of_the_rows_alone_asks_the_same_question(
    column: str, once: bool
) -> None:
    params: tuple[object, ...] = (0,) if "?" in column else ()
    message = _message(f"SELECT {column} FROM o", [params] * 6)
    assert ("run it once" in message) is once


def test_an_aggregate_with_other_literals_is_another_question() -> None:
    collector = QueryCollector()
    collector.statements.extend(
        StatementEvent(
            f"SELECT count(*) FROM o JOIN u ON u.id = {i}", SITE, None, parameters=()
        )
        for i in range(6)
    )
    (found,) = detect(collector, relationship_threshold=2, repeat_threshold=5)
    assert "run it once" not in make_finding(found).message


def test_a_refresh_is_fixed_by_the_real_primary_key() -> None:
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(Badge(code=code) for code in range(1, 7))
        session.commit()
        badges = session.scalars(select(Badge)).all()
        with record_queries() as log:
            for badge in badges:
                session.refresh(badge)
        (snippet,) = re.findall(r"select\(Badge\).*", _loop_message(log))
        ids = [badge.code for badge in badges]
        session.execute(update(Badge).values(text="new"), execution_options=NO_SYNC)
        assert {badge.text for badge in badges} == {"old"}
        scope = {"select": select, "Badge": Badge, "ids": ids}
        assert len(session.scalars(eval(snippet, scope)).all()) == 6
        assert {badge.text for badge in badges} == {"new"}


def test_a_refresh_by_a_composite_key_names_no_column() -> None:
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session, record_queries() as log:
        session.add_all(Seat(row=row, number=1) for row in range(1, 7))
        session.commit()
        for seat in session.scalars(select(Seat)).all():
            session.refresh(seat)
    message = _loop_message(log)
    assert ".in_(" not in message
    assert "populate_existing=True" in message


def test_the_suggested_bulk_update_takes_any_primary_key() -> None:
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(Badge(code=code) for code in range(1, 7))
        session.commit()
        with record_queries() as log:
            for badge in session.scalars(select(Badge)).all():
                badge.text = f"t{badge.code}"
                session.flush()
            session.rollback()
        (found,) = detect(
            log._collector,
            relationship_threshold=2,
            repeat_threshold=5,
            column_load_threshold=99,
            write_loop_threshold=5,
        )
        message = make_finding(found).message
        assert "with the primary key" in message
        (snippet,) = re.findall(r"session\.execute\(update\(Model\), rows\)", message)
        rows = [{"code": code, "text": f"t{code}"} for code in range(1, 7)]
        eval(
            snippet,
            {"session": session, "update": update, "Model": Badge, "rows": rows},
        )
        texts = session.execute(select(Badge.code, Badge.text)).all()
        assert [tuple(row) for row in texts] == [(n, f"t{n}") for n in range(1, 7)]


@pytest.mark.parametrize("name", ["tools", "desk"])
@pytest.mark.parametrize("subclass", ["Engineer", "Clerk"])
def test_a_relationship_of_a_subclass_is_loaded_from_the_query_of_its_base(
    subclass: str, name: str
) -> None:
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for cls in (Engineer, Lead, Clerk):
            session.add_all(cls(tools=[Tool(), Tool()], desk=Desk()) for _ in range(3))
        session.commit()
    owner = {"Engineer": Engineer, "Clerk": Clerk}[subclass]

    def read(session: Session, query: Any) -> list[object]:
        found: list[object] = []
        for worker in session.scalars(query):
            if isinstance(worker, owner):
                value = getattr(worker, name)
                found.append(
                    [t.id for t in value] if isinstance(value, list) else value.id
                )
        return found

    with Session(engine) as session, record_queries() as log:
        wanted = read(session, select(Worker).order_by(Worker.id))
    message = _relationship(log._collector)
    snippet = "".join(
        line.strip() for line in message[message.index("select(Worker)") :].splitlines()
    )
    scope = {
        "select": select,
        "selectin_polymorphic": selectin_polymorphic,
        "selectinload": selectinload,
        "joinedload": joinedload,
        **{c.__name__: c for c in (Worker, Engineer, Clerk)},
    }
    with Session(engine) as session, record_queries() as log:
        query = eval(snippet, scope).order_by(Worker.id)
        assert read(session, query) == wanted
    lazy = [x for x in log._collector.relationship_loads if x.parent_key is not None]
    assert lazy == []


def test_a_subclass_query_keeps_the_usual_option() -> None:
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(Engineer(tools=[Tool()], desk=Desk()) for _ in range(3))
        session.commit()
    with Session(engine) as session, record_queries() as log:
        for worker in session.scalars(select(Engineer)):
            assert worker.tools
    message = _relationship(log._collector)
    assert "select(Engineer).options(selectinload(Engineer.tools))" in message
    assert "polymorphic" not in message


@pytest.mark.parametrize(
    "column",
    [
        "coalesce(sum(orders.total), ?)",
        "COALESCE(SUM(orders.total), 0)",
        "CAST(coalesce(sum(orders.total), ?) AS INTEGER)",
        "round(avg(orders.total), ?)",
    ],
)
def test_an_aggregate_with_a_default_is_grouped_not_fetched_with_in(
    column: str,
) -> None:
    # one total for all the keys is what WHERE user_id IN (...) would give
    sql = f"SELECT {column} AS t FROM orders WHERE orders.user_id = ?"
    params = [(i,) if "?" not in column else (0, i) for i in range(6)]
    assert ".group_by(" in _message(sql, params)
    assert "annotate(" in _message(sql, params, ORM_DJANGO)


@pytest.mark.parametrize(
    "column",
    ["coalesce(orders.total, ?)", "lower(orders.name)", "f(sum(orders.total))"],
)
def test_a_function_of_a_column_is_no_aggregate(column: str) -> None:
    sql = f"SELECT {column} AS t FROM orders WHERE orders.user_id = ?"
    message = _message(sql, [(i,) * sql.count("?") for i in range(6)])
    assert ".group_by(" not in message


def _touched(eager: bool, python: bool = False, update: bool = True) -> QueryLog:
    """Items changed and flushed one by one, whose ``updated`` is read after it."""

    class Local(DeclarativeBase):
        pass

    class Item(Local):
        # the models of the other calls may still be mapped
        __tablename__ = f"touched_{eager}_{python}_{update}".lower()
        __mapper_args__: ClassVar[dict[str, Any]] = {"eager_defaults": eager}

        id: Mapped[int] = mapped_column(primary_key=True)
        price: Mapped[int]
        updated: Mapped[str] = mapped_column(
            default="", onupdate=(lambda: "now") if python else func.current_timestamp()
        )

    engine = create_engine("sqlite://", poolclass=StaticPool)
    Local.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(Item(price=i) for i in range(6))
        session.commit()
        items = session.scalars(select(Item)).all()
        with record_queries() as log:
            for item in items:
                if update:
                    item.price += 1
                    session.flush()
                else:
                    session.expire(item, ["updated"])
                assert item.updated is not None
    return log


def test_a_column_the_update_sets_is_returned_by_the_update() -> None:
    message = _loop_message(_touched(eager=False))
    assert 'eager_defaults": True} on Item' in message
    assert "updated" in message.partition("fix:")[2]


@pytest.mark.sqlite_only("MySQL has no UPDATE ... RETURNING")
def test_eager_defaults_saves_the_reads() -> None:
    log = _touched(eager=True)
    assert not [q for q in log.queries if q.sql.startswith("SELECT")]


def test_a_value_set_in_python_saves_the_reads() -> None:
    log = _touched(eager=False, python=True)
    assert not [q for q in log.queries if q.sql.startswith("SELECT")]


def test_the_column_an_update_sets_is_known_in_the_quotes_of_mysql() -> None:
    class Local(DeclarativeBase):
        pass

    class Stamped(Local):
        __tablename__ = "stamped"

        id: Mapped[int] = mapped_column(primary_key=True)
        updated: Mapped[str] = mapped_column(onupdate=func.current_timestamp())

    table = Stamped.__tablename__
    sql = f"SELECT `{table}`.`updated` \nFROM `{table}` \nWHERE `{table}`.`id` = %s"
    assert set_by_update(sql) == ["updated"]


def test_a_column_read_without_an_update_keeps_the_general_fix() -> None:
    message = _loop_message(_touched(eager=False, update=False))
    assert "do not expire() them" in message
    assert "if each row was updated first" in message


@pytest.mark.sqlite_only("MySQL has no UPDATE ... RETURNING")
@pytest.mark.parametrize("on_base", [True, False])
def test_eager_defaults_is_suggested_on_the_base_class(on_base: bool) -> None:
    class Local(DeclarativeBase):
        pass

    class Vehicle(Local):
        __tablename__ = "touched_vehicle"
        __mapper_args__: ClassVar[dict[str, Any]] = {
            "polymorphic_on": "kind",
            "eager_defaults": on_base,
        }

        id: Mapped[int] = mapped_column(primary_key=True)
        kind: Mapped[str]
        price: Mapped[int]
        updated: Mapped[str] = mapped_column(
            default="", onupdate=func.current_timestamp()
        )

    class Car(Vehicle):
        __mapper_args__: ClassVar[dict[str, Any]] = {
            "polymorphic_identity": "car",
            "eager_defaults": True,
        }

    engine = create_engine("sqlite://", poolclass=StaticPool)
    Local.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(Car(price=i) for i in range(6))
        session.commit()
        cars = session.scalars(select(Car)).all()
        with record_queries() as log:
            for car in cars:
                car.price += 1
                session.flush()
                assert car.updated
    if on_base:
        assert not [q for q in log.queries if q.sql.startswith("SELECT")]
    else:  # on the subclass alone it changes nothing
        assert 'eager_defaults": True} on Vehicle' in _loop_message(log)


def test_an_expired_column_keeps_the_general_fix(orders: Session) -> None:
    found = orders.scalars(select(Order)).all()
    with record_queries() as log:
        for order in found:
            orders.expire(order, ["created"])
            assert order.created is not None
    message = _loop_message(log)
    assert "do not expire() them" in message
    assert "eager_defaults" not in message


@pytest.mark.parametrize(
    "cast",
    [
        "NUMERIC(10, 2)",
        "FLOAT(10)",
        "VARCHAR(20)",
        "TIMESTAMP(3) WITH TIME ZONE",
        "INTERVAL (3)",
        "INTEGER[]",
        "app.mood",
        '"App"."Mood"',
        "DOUBLE PRECISION",
    ],
)
def test_the_key_is_known_behind_a_cast_with_a_size(cast: str) -> None:
    sql = f"SELECT x FROM page WHERE page.site = $1::{cast}"
    params: list[object] = [(i,) for i in range(6)]
    assert "WHERE page.site IN (...) with every value" in _message(sql, params)
    message = _message(f"{sql} ORDER BY page.day LIMIT 1", params)
    assert "row_number()" in message
    # another condition is still seen behind the cast
    assert "with every value" not in _message(f"{sql} AND page.id = $2", params)


@pytest.mark.parametrize("parameter", ["%s", "?"])
def test_the_key_is_known_in_the_quotes_of_mysql(parameter: str) -> None:
    # Django quotes every name, SQLAlchemy the reserved words and mixed case
    sql = f"SELECT `page`.`id` FROM `page` WHERE `page`.`{{}}` = {parameter}{{}}"
    params: list[object] = [(i,) for i in range(6)]
    for orm in ("sqlalchemy", ORM_DJANGO):
        assert "page.slug" in _message(sql.format("slug", ""), params, orm)
    tail = " ORDER BY `page`.`day` DESC LIMIT 1"
    message = _message(sql.format("site", tail), params)
    assert "row_number()" in message
    assert "here the key is page.site" in message
    assert "row_number()" not in _message(sql.format("slug", tail), params)
    # an order by the key itself is a lookup of one row
    tail = " ORDER BY `page`.`site` LIMIT 1"
    assert "row_number()" not in _message(sql.format("site", tail), params)


@pytest.mark.parametrize(
    "driver", ["asyncpg", "psycopg", "pg8000", "psycopg2", "pymysql", "aiomysql"]
)
def test_the_key_is_known_for_every_column_type_of_a_driver(driver: str) -> None:
    dialect = registry.load(
        f"{'mysql' if 'mysql' in driver else 'postgresql'}.{driver}"
    )()
    types = [
        Numeric(10, 2),
        Float(10),
        String(20),
        DateTime(timezone=True),
        Time(),
        Uuid(),
        BigInteger(),
        Interval(),
        LargeBinary(9),
    ]
    for kind in types:
        table = Table("t", MetaData(), Column("Key", kind))
        query = select(literal_column("1")).select_from(table)
        sql = str(
            query.where(table.c.Key == bindparam("Key_1", type_=kind)).compile(
                dialect=dialect
            )
        )
        message = _message(sql, [{"Key_1": i} for i in range(6)])
        assert "WHERE t.Key IN (...) with every value" in message, sql


def test_a_key_with_a_reserved_name_is_known_on_the_database() -> None:
    # quoted by every dialect, in its own quotes
    class Local(DeclarativeBase):
        pass

    class Rank(Local):
        __tablename__ = "order"

        id: Mapped[int] = mapped_column(primary_key=True)
        group: Mapped[int]
        code: Mapped[int] = mapped_column("Key", unique=True)

    engine = create_engine("sqlite://", poolclass=StaticPool)
    Local.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(Rank(group=i % 6, code=i) for i in range(12))
        session.commit()
        with record_queries() as firsts:
            for key in range(6):
                query = select(Rank).where(Rank.group == key).order_by(Rank.code.desc())
                assert session.scalars(query.limit(1)).one().code == key + 6
        with record_queries() as lookups:
            for key in range(6):
                assert session.scalars(select(Rank).where(Rank.code == key)).one()
    message = _loop_message(firsts)
    assert "row_number()" in message
    assert "here the key is order.group" in message
    assert "WHERE order.Key IN (...) with every value" in _loop_message(lookups)


@pytest.mark.parametrize(
    "bind",
    [
        "CAST(%s AS uuid)",
        "CAST(%s AS UNSIGNED)",
        "CAST(:site AS DOUBLE PRECISION)",
        "cast( ? as numeric(10, 2) )",
        "CAST(%(site)s AS app.mood)",
        "%s::uuid",
        ":site::uuid",
    ],
)
def test_the_key_is_known_behind_a_cast_written_by_hand(bind: str) -> None:
    params: list[object] = [(i,) for i in range(6)]
    sql = f"SELECT x FROM page WHERE page.site = {bind}"
    assert "WHERE page.site IN (...) with every value" in _message(sql, params)
    message = _message(f"{sql} ORDER BY page.day LIMIT 1", params)
    assert "row_number()" in message
    # a value made of the parameter, or one of two conditions, is no key alone
    for tail in (" OR page.id > 3", " + 1", " || 'x'"):
        assert "with every value" not in _message(sql + tail, params)


def test_the_cast_written_by_hand_runs_and_names_the_key(orders: Session) -> None:
    query = text("SELECT id FROM orders WHERE user_id = CAST(:u AS DECIMAL)")
    single = []
    with record_queries() as log:
        for key in range(1, 4):
            for _ in range(2):
                single.append(orders.scalars(query, {"u": key}).all())
    assert "here: WHERE user_id IN (...) with every value" in _loop_message(log)
    together = select(Order.id).where(Order.user_id.in_([1, 2, 3]))
    assert sorted(orders.scalars(together)) == sorted(
        {i for ids in single for i in ids}
    )


@pytest.mark.parametrize(
    ("tables", "column", "rows"),
    [
        ("other o, page p", "p.site", True),
        ("other AS o, main.page AS p", "p.site", True),
        ("page p, other o", "p.site", True),
        ("other o,page p", "p.site", True),
        ("other o, page p", "o.site", False),
        ("other o, page p", "p.slug", False),
        ('"other" "o", "page" "p"', '"p"."site"', True),
        # one name for two things: not known which
        ("page p, (SELECT 1 FROM other p) q", "p.site", False),
    ],
)
def test_the_table_of_an_alias_is_found_after_a_comma(
    tables: str, column: str, rows: bool
) -> None:
    sql = f"SELECT x, day FROM {tables} WHERE {column} = ? ORDER BY day LIMIT ?"
    message = _message(sql, [(i, 1) for i in range(6)])
    assert ("partition_by=" in message) is rows


def test_a_column_label_is_no_alias_of_a_table() -> None:
    for table in ("other p", "(SELECT * FROM other) p"):
        sql = f"SELECT o.day, page p FROM {table} WHERE p.site = ? ORDER BY day LIMIT ?"
        assert "partition_by=" not in _message(sql, [(i, 1) for i in range(6)])


def test_a_comma_join_with_its_condition_in_where_is_another_condition() -> None:
    sql = (
        "SELECT p.id FROM other o, page p "
        "WHERE p.site = o.id AND o.id = ? ORDER BY p.day LIMIT ?"
    )
    message = _message(sql, [(i, 1) for i in range(6)])
    assert "PARTITION BY o.id" in message
    assert "is enough" not in message  # a join: several rows for a unique key
    assert "(the key is o.id: keep the other conditions of the WHERE)" in message
