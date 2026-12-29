"""The fix a finding suggests fits what the loop did (from realistic suites)."""

from __future__ import annotations

import pytest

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

SITE = CallSite(filename="app.py", lineno=1, function="f")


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


def test_an_aggregate_per_day_is_grouped_by_the_day() -> None:
    sql = "SELECT count(id) FROM orders WHERE created >= ? AND created < ?"
    days: list[object] = [(f"2026-01-0{i}", f"2026-01-0{i + 1}") for i in range(1, 7)]
    assert "group_by(func.date(" in _message(sql, days)
    assert "TruncDate(" in _message(sql, days, ORM_DJANGO)
    # with a key it is still one number per key
    per_user = "SELECT count(id) FROM orders WHERE user_id = ? AND created >= ?"
    keyed: list[object] = [(i, "2026-01-01") for i in range(6)]
    assert "Child.parent_id" in _message(per_user, keyed)


def test_a_page_after_a_date_says_when_it_is_no_loop() -> None:
    sql = "SELECT id FROM orders WHERE created > ? ORDER BY created LIMIT ?"
    message = _message(sql, [(f"2026-01-0{i}", 5) for i in range(1, 7)])
    assert "page by page" in message
    assert 'ignore("repeated-statement")' in message


def test_a_django_lookup_by_another_column_names_it() -> None:
    sql = 'SELECT "p"."id" FROM "p" WHERE "p"."title" = %s LIMIT 21'
    message = _message(sql, [(str(i),) for i in range(6)], ORM_DJANGO)
    assert "here the key is p.title" in message


def _tree(orm: str, depth: int) -> RelationshipFinding:
    collector = QueryCollector()
    for i in range(6):
        path = (("Topic.children", False),) if i >= 6 - depth else ()
        collector.relationship_loads.append(
            RelationshipLoadEvent(
                "Topic.children",
                i,
                SITE,
                parent=ParentLoad(SITE, "Topic", path),
                orm=orm,
            )
        )
    (found,) = detect(collector, relationship_threshold=2, repeat_threshold=5)
    assert isinstance(found, RelationshipFinding)
    return found


def test_a_walk_down_a_tree_needs_more_than_one_level() -> None:
    message = make_finding(_tree("sqlalchemy", 5)).message
    assert "recursion_depth=-1" in message
    message = make_finding(_tree(ORM_DJANGO, 5)).message
    assert '"children__children"' in message
    # one level of the tree: the usual option loads it
    assert "recursion_depth" not in make_finding(_tree("sqlalchemy", 0)).message


def test_a_sum_per_parent_is_annotated_not_prefetched() -> None:
    finding = RelationshipFinding(
        "User.posts",
        6,
        SITE,
        'SELECT SUM("post"."views") AS "s" FROM "post" WHERE "post"."author_id" = %s',
        orm=ORM_DJANGO,
    )
    message = make_finding(finding).message
    assert 'User.objects.annotate(n=Sum("posts__..."))' in message
    assert "prefetch_related" not in message
