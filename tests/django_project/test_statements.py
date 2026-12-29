"""Statements through the execute wrapper: the events, budgets, repeats, write loops."""

from __future__ import annotations

from typing import Any

import pytest
from django.db import connection, connections, transaction
from django.db.models import Case, When

from pytest_queryguard import QueryBudgetExceeded, record_queries
from pytest_queryguard.detectors import RepeatFinding, WriteLoopFinding
from pytest_queryguard.events import ORM_DJANGO
from pytest_queryguard.messages import make_finding

from .helpers import detections, labels, measure
from .library.models import Author, Book, Publisher, Review

pytestmark = [pytest.mark.allow_nplusone, pytest.mark.usefixtures("seeded")]


def test_a_statement_is_recorded_with_its_call_site_and_time() -> None:
    with measure() as collector:
        names = list(
            Author.objects.filter(name="author 1").values_list("name", flat=True)
        )
    assert names == ["author 1"]
    (stmt,) = collector.statements
    assert stmt.sql.startswith("SELECT")
    assert "%s" in stmt.sql
    assert list(stmt.parameters) == ["author 1"]  # type: ignore[call-overload]
    assert stmt.orm == ORM_DJANGO
    assert stmt.callsite is not None
    assert stmt.callsite.filename == __file__
    assert (
        stmt.callsite.function
        == "test_a_statement_is_recorded_with_its_call_site_and_time"
    )
    assert stmt.duration is not None and stmt.duration >= 0
    assert collector.db_time > 0
    assert stmt.scope is not None


def test_executemany_is_one_statement_without_parameters() -> None:
    with measure() as collector, connection.cursor() as cursor:
        cursor.executemany(
            "UPDATE library_book SET pages = %s WHERE id = %s", [(1, 1), (2, 2)]
        )
    (stmt,) = collector.statements
    assert stmt.executemany
    assert stmt.parameters is None


def test_nothing_is_recorded_outside_a_measurement() -> None:
    with measure() as collector:
        pass
    Author.objects.count()
    assert collector.statements == []


def test_the_wrapper_comes_first_and_survives_a_user_wrapper() -> None:
    seen: list[str] = []

    def mine(execute, sql, params, many, context):  # type: ignore[no-untyped-def]
        seen.append(sql)
        return execute(sql, params, many, context)

    with measure() as collector:
        with connection.execute_wrapper(mine):
            Author.objects.count()
        Author.objects.count()
    assert len(seen) == 1
    assert len(collector.statements) == 2
    assert (
        connection.execute_wrappers[0].__module__ == "pytest_queryguard.django_backend"
    )


def test_a_get_in_a_loop_is_a_repeated_statement() -> None:
    with measure() as collector:
        for pk in range(1, 7):
            Book.objects.get(pk=pk)
    (finding,) = detections(collector)
    assert finding.count == 6
    assert ("repeated-statement",) == tuple(k for k, _ in labels(collector))
    text = make_finding(finding).message
    assert "in_bulk(ids)" in text


def test_a_count_of_a_relation_in_a_loop_suggests_annotate() -> None:
    with measure() as collector:
        for author in Author.objects.all():
            author.books.count()
    (finding,) = detections(collector)
    text = make_finding(finding).message
    assert "Author.books was lazy-loaded" in text
    assert 'Author.objects.prefetch_related("books")' in text
    assert 'or count them with it: Author.objects.annotate(n=Count("books"))' in text


def test_a_count_by_filter_in_a_loop_suggests_a_grouped_query() -> None:
    with measure() as collector:
        for pk in range(1, 7):
            Book.objects.filter(author_id=pk).count()
    (finding,) = detections(collector)
    text = make_finding(finding).message
    assert "fix: compute it for every item in one query" in text
    assert "annotate(n=Count(" in text
    assert "in_bulk(ids)" not in text


def test_savepoints_are_counted_but_never_repeat() -> None:
    with measure() as collector:
        for i in range(6):
            with transaction.atomic():
                Publisher.objects.create(name=f"p{i}")
    savepoints = [s for s in collector.statements if "SAVEPOINT" in s.sql.upper()]
    assert len(savepoints) >= 6
    assert detections(collector) == []


def test_save_in_a_loop_is_a_write_loop() -> None:
    with measure() as collector:
        for i in range(4):
            Publisher.objects.create(name=f"new {i}")
    (finding,) = detections(collector, write_loop_threshold=2)
    assert isinstance(finding, WriteLoopFinding)
    assert finding.count == 4
    assert finding.verb == "INSERT"
    assert "bulk_create(rows)" in make_finding(finding).message


def test_bulk_create_is_no_write_loop_even_in_batches_of_one() -> None:
    with measure() as collector:
        Publisher.objects.bulk_create(
            [Publisher(name=f"bulk {i}") for i in range(4)], batch_size=1
        )
    inserts = [s for s in collector.statements if s.sql.startswith("INSERT")]
    assert len(inserts) == 4
    assert len({s.flush for s in inserts}) == 1
    assert detections(collector, write_loop_threshold=2) == []


def test_bulk_update_in_batches_is_one_unit() -> None:
    books = list(Book.objects.all()[:4])
    for book in books:
        book.pages += 1
    with measure() as collector:
        Book.objects.bulk_update(books, ["pages"], batch_size=1)
    assert detections(collector, write_loop_threshold=2) == []


def test_bulk_update_per_chunk_is_no_write_loop() -> None:
    books = list(Book.objects.all()[:4])
    with measure() as collector:
        for start in (0, 2):
            Book.objects.bulk_update(books[start : start + 2], ["pages", "title"])
    assert detections(collector, write_loop_threshold=2) == []


def test_an_update_of_one_row_with_a_case_is_a_write_loop() -> None:
    books = list(Book.objects.all()[:4])
    with measure() as collector:
        for book in books:
            Book.objects.filter(pk=book.pk, pages__in=[1, 2]).update(
                pages=Case(When(pages=1, then=2), When(pages=2, then=3))
            )
    (finding,) = detections(collector, write_loop_threshold=2)
    assert isinstance(finding, WriteLoopFinding)
    assert finding.count == 4


def test_a_cascade_delete_is_one_unit() -> None:
    with measure() as collector:
        Author.objects.filter(pk__in=[1, 2, 3]).delete()
    assert detections(collector, write_loop_threshold=2) == []


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE library_book SET pages = %s WHERE id = 1",
        (
            "WITH c AS (SELECT %s AS n) "
            "UPDATE library_book SET pages = 1 WHERE id IN (SELECT n FROM c)"
        ),
    ],
)
def test_the_writes_of_one_unit_share_it_however_they_start(sql: str) -> None:
    from pytest_queryguard import django_backend

    def write(self: object) -> None:
        with connection.cursor() as cursor:
            for i in range(3):
                cursor.execute(sql, [i])

    with measure() as collector:
        django_backend._in_unit(write)(None)
    assert len({s.flush for s in collector.statements}) == 1
    assert detections(collector, write_loop_threshold=2) == []
    with measure() as collector:
        write(None)
    (finding,) = detections(collector, write_loop_threshold=2)
    assert isinstance(finding, WriteLoopFinding)
    assert finding.verb == "UPDATE"


def _touch_the_book(sender: object, instance: Review, **kwargs: object) -> None:
    Book.objects.filter(pk=instance.book_id).update(pages=1)  # a write per row


def test_a_receivers_writes_are_no_part_of_the_delete() -> None:
    from django.db.models.signals import post_delete

    post_delete.connect(_touch_the_book, sender=Review)
    try:
        with measure() as collector:
            Review.objects.filter(pk__in=[1, 2, 3, 4]).delete()
    finally:
        post_delete.disconnect(_touch_the_book, sender=Review)
    (finding,) = detections(collector, write_loop_threshold=2)
    assert isinstance(finding, WriteLoopFinding)
    assert finding.verb == "UPDATE"
    assert finding.count == 4


def test_delete_in_a_loop_is_a_write_loop() -> None:
    reviews = list(Review.objects.all()[:4])
    with measure() as collector:
        for review in reviews:
            review.delete()
    found = labels(collector, write_loop_threshold=2)
    assert [kind for kind, _ in found] == ["write-loop"]


def test_a_related_managers_delete_is_no_lazy_load() -> None:
    # Book has reviews (a cascade): delete() reads the books first, with the
    # related manager's queryset, which is no read of the relation
    authors = list(Author.objects.all())
    with measure() as collector:
        for author in authors:
            author.books.filter(pages__gte=0).delete()
    assert collector.relationship_loads == []
    found = labels(collector, write_loop_threshold=2)
    assert "relationship-load" not in {kind for kind, _ in found}


@pytest.mark.django_db(transaction=True)
def test_the_set_up_of_a_new_connection_is_not_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # as MySQL's init_connection_state sets the isolation level through a
    # cursor of Django's when a test opens a new connection
    wrapper = connections["default"]
    original = type(wrapper).init_connection_state

    def init_connection_state(self) -> None:  # type: ignore[no-untyped-def]
        original(self)
        with self.cursor() as cursor:
            cursor.execute("SELECT 1")

    monkeypatch.setattr(type(wrapper), "init_connection_state", init_connection_state)
    # a new connection that is the same in-memory database
    wrapper.ensure_connection()
    current = wrapper.connection
    monkeypatch.setattr(type(wrapper), "get_new_connection", lambda *a: current)
    with measure() as collector:
        wrapper.connect()
        assert Publisher.objects.count() == 2
    assert [s.sql.split()[0] for s in collector.statements] == ["SELECT"]
    assert "COUNT" in collector.statements[0].sql


def test_record_queries_sees_django() -> None:
    with record_queries() as log:
        Author.objects.count()
        Book.objects.count()
    assert log.count == 2
    assert all(q.sql.startswith("SELECT") for q in log)


def test_a_budget_fails_on_django_statements(queryguard) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(QueryBudgetExceeded), queryguard.max_queries(1):
        Author.objects.count()
        Book.objects.count()


def test_each_request_is_a_scope_of_its_own(client) -> None:  # type: ignore[no-untyped-def]
    with measure() as collector:
        for _ in range(2):
            assert client.get("/books/three/").status_code == 200
    gets = [s for s in collector.statements if "library_book" in s.sql]
    assert len(gets) == 6
    assert len({s.scope for s in gets}) == 2
    # three gets in each request: a request counts on its own, also with the
    # default scope (the test's loop over requests is no loop of the view)
    assert detections(collector) == []
    assert detections(collector, scope="session") == []


def test_statements_outside_requests_still_count_for_the_whole_test(client) -> None:  # type: ignore[no-untyped-def]
    with measure() as collector:
        for _ in range(2):
            assert client.get("/books/three/").status_code == 200
        for pk in (1, 2, 3, 4, 5):
            Book.objects.get(pk=pk)
    (finding,) = detections(collector)
    # the five gets of the test body, not the six of the two requests
    assert finding.count == 5


@pytest.mark.django_db(transaction=True)
def test_the_async_orm_has_the_awaiting_line_as_call_site() -> None:
    import asyncio

    async def titles() -> list[str]:
        books = [await Book.objects.aget(pk=pk) for pk in (1, 2, 3)]
        more = [b async for b in Book.objects.filter(author_id=1)]
        return [b.title for b in books + more]

    with measure() as collector:
        assert len(asyncio.run(titles())) == 6
    sites = {
        (s.callsite.function if s.callsite else None) for s in collector.statements
    }
    assert sites == {"titles"}


@pytest.mark.django_db(transaction=True)
def test_aiterator_has_the_awaiting_line_as_call_site() -> None:
    import asyncio

    async def titles() -> list[str]:
        return [b.title async for b in Book.objects.filter(author_id=1).aiterator()]

    with measure() as collector:
        assert len(asyncio.run(titles())) == 3
    sites = {
        (s.callsite.function if s.callsite else None) for s in collector.statements
    }
    assert sites == {"titles"}


@pytest.mark.django_db(transaction=True)
def test_async_relation_loads_have_the_awaiting_line() -> None:
    import asyncio

    async def shelves() -> list[list[str]]:
        authors = [a async for a in Author.objects.all()]
        shelves = []
        for author in authors:
            shelves.append([b.title async for b in author.books.all()])
        return shelves

    with measure() as collector:
        assert len(asyncio.run(shelves())) == 6
    loads = collector.relationship_loads
    assert len(loads) == 6
    assert {load.callsite.function for load in loads if load.callsite} == {"shelves"}


@pytest.mark.django_db(transaction=True)
def test_async_client_requests_are_scopes_that_end() -> None:
    import asyncio

    from django.test import AsyncClient

    async def two_requests() -> None:
        client = AsyncClient()
        for _ in range(2):
            assert (await client.get("/books/three/")).status_code == 200

    with measure() as collector:
        asyncio.run(two_requests())
        Author.objects.count()
    gets = [s for s in collector.statements if "library_book" in s.sql]
    after = collector.statements[-1]
    # also before Django 6.1, whose Signal.asend runs the sync receivers of
    # request_started in a task of their own (seen on strawberry-django)
    assert len({s.scope for s in gets}) == 2
    assert after.scope not in {s.scope for s in gets}
    assert detections(collector) == []


@pytest.mark.django_db(transaction=True)
def test_async_client_requests_count_on_their_own() -> None:
    import asyncio

    from django.test import AsyncClient

    async def requests() -> None:
        client = AsyncClient()
        for pk in range(1, 7):
            assert (await client.get(f"/async/books/{pk}/")).json()["author"]
        # one request whose view gets a book per item
        assert (await client.get("/async/books/six/")).status_code == 200

    with measure() as collector:
        asyncio.run(requests())
    (finding,) = detections(collector)
    # the six gets of the one view, not the six requests of one book each
    assert isinstance(finding, RepeatFinding)
    assert finding.count == 6
    assert finding.first is not None
    assert finding.first.function == "six_books_async"


@pytest.mark.django_db(transaction=True)
def test_asgi_handler_requests_count_on_their_own() -> None:
    import asyncio

    from django.core.handlers.asgi import ASGIHandler

    async def get(path: str) -> list[dict[str, object]]:
        sent: list[dict[str, object]] = []
        body_read = False

        async def receive() -> dict[str, object]:
            nonlocal body_read
            if not body_read:
                body_read = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.Event().wait()  # no disconnect; cancelled at the end
            return {"type": "http.disconnect"}

        async def send(message: dict[str, object]) -> None:
            sent.append(message)

        scope = {"type": "http", "method": "GET", "path": path, "query_string": b""}
        await ASGIHandler()({**scope, "headers": []}, receive, send)
        return sent

    async def requests() -> None:
        for pk in range(1, 7):
            assert (await get(f"/async/books/{pk}/"))[0]["status"] == 200

    with measure() as collector:
        asyncio.run(requests())
    gets = [s for s in collector.statements if "library_book" in s.sql]
    assert len({s.scope for s in gets}) == 6
    assert detections(collector) == []


async def _content(response: Any) -> bytes:
    from asgiref.sync import sync_to_async

    if response.is_async:
        return b"".join([part async for part in response.streaming_content])
    # a sync body (as Django's ASGI handler reads it): in a thread
    return await sync_to_async(b"".join)(response.streaming_content)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", ["stream/async", "stream", "file"])
def test_a_streamed_body_counts_in_its_async_request(path: str) -> None:
    # the body is read from the database while the test consumes it, after
    # the client returned (a review of #386)
    import asyncio

    from django.test import AsyncClient

    async def requests() -> None:
        client = AsyncClient()
        for pk in range(1, 7):
            response = await client.get(f"/{path}/{pk}/")
            assert await _content(response)

    with measure() as collector:
        asyncio.run(requests())
    gets = [s for s in collector.statements if "library_book" in s.sql]
    assert len(gets) == 6
    assert len({s.scope for s in gets}) == 6
    assert detections(collector, scope="session") == []


@pytest.mark.parametrize("path", ["stream", "file"])
def test_a_streamed_body_counts_in_its_request(client, path: str) -> None:  # type: ignore[no-untyped-def]
    with measure() as collector:
        for pk in range(1, 7):
            assert b"".join(client.get(f"/{path}/{pk}/").streaming_content)
    gets = [s for s in collector.statements if "library_book" in s.sql]
    assert len(gets) == 6
    assert len({s.scope for s in gets}) == 6
    assert detections(collector, scope="session") == []


def test_only_a_request_is_a_boundary_with_the_test_scope() -> None:
    from pytest_queryguard.collector import RequestScope, boundary

    assert boundary(RequestScope(3)) == 3
    assert boundary(3) is None


def test_a_connection_check_repeated_through_a_cursor_is_not_a_repeat() -> None:
    with measure() as collector:
        for _ in range(8):
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.execute("SELECT CURRENT_TIMESTAMP")
    assert len(collector.statements) == 16
    assert detections(collector) == []


def test_a_sequence_like_read_through_a_cursor_is_still_a_repeat() -> None:
    with measure() as collector:
        for pk in range(8):
            with connection.cursor() as cursor:
                cursor.execute("SELECT %s", [pk])
    (finding,) = detections(collector)
    assert isinstance(finding, RepeatFinding)
