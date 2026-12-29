"""The fix a finding suggests fits what the loop did (from realistic suites)."""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from sqlalchemy import ForeignKey, and_, case, create_engine, func, select
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    aliased,
    mapped_column,
    relationship,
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
        "SELECT sum(total) FROM orders WHERE a >= ? AND a < ?",
        # these count something else than the rows
        "SELECT count(DISTINCT user_id) FROM orders WHERE a >= ? AND a < ?",
        "SELECT count(paid_at) FROM orders WHERE a >= ? AND a < ?",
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
    assert dict(rows.tuples().all()) == wanted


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
