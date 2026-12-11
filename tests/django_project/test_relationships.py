"""Lazy loads of relations: what is an N+1, what is not, and what the fix says."""

from __future__ import annotations

import copy
import pickle

import django
import pytest
from django.db import models
from django.db.models import Prefetch

from pytest_queryguard.detectors import RelationshipFinding, RepeatFinding
from pytest_queryguard.messages import make_finding

from .helpers import detections, labels, measure
from .library.models import Author, Book, Fussy, Place, Publisher, Tag

pytestmark = [pytest.mark.allow_nplusone, pytest.mark.usefixtures("seeded")]

REL = "relationship-load"


def _one(collector) -> RelationshipFinding:  # type: ignore[no-untyped-def]
    found = detections(collector)
    assert len(found) == 1, found
    (finding,) = found
    assert isinstance(finding, RelationshipFinding)
    return finding


def test_foreign_key_in_a_loop() -> None:
    with measure() as collector:
        names = [book.author.name for book in Book.objects.all()]  # the N+1
    assert len(names) == 18
    finding = _one(collector)
    assert finding.relationship == "Book.author"
    assert finding.count == 18
    assert finding.scalar
    assert finding.parent_site is not None
    assert finding.parent_site.function == "test_foreign_key_in_a_loop"
    assert finding.parent_root == "Book"
    assert all(s.lazy_load for s in collector.statements[1:])
    text = make_finding(finding).message
    assert 'Book.objects.select_related("author")' in text
    assert "FETCH_PEERS" in text


def test_select_related_fixes_it() -> None:
    with measure() as collector:
        names = [b.author.name for b in Book.objects.select_related("author")]
    assert len(names) == 18
    assert len(collector.statements) == 1
    assert detections(collector) == []


def test_reverse_foreign_key_in_a_loop() -> None:
    with measure() as collector:
        counts = [len(a.books.all()) for a in Author.objects.all()]
    assert counts == [3] * 6
    finding = _one(collector)
    assert finding.relationship == "Author.books"
    assert finding.count == 6
    assert not finding.scalar
    assert 'Author.objects.prefetch_related("books")' in make_finding(finding).message


def test_prefetch_related_fixes_it_and_keeps_the_cache() -> None:
    with measure() as collector:
        authors = list(Author.objects.prefetch_related("books"))
        titles = [[b.title for b in a.books.all()] for a in authors]
        counts = [a.books.count() for a in authors]
    assert counts == [3] * 6
    assert titles[0] == ["book 0.0", "book 0.1", "book 0.2"]
    assert len(collector.statements) == 2
    assert detections(collector) == []
    assert authors[0].books.all()._result_cache is not None


def test_filter_on_a_prefetched_relation_queries_again() -> None:
    # a query of its own per author, which the prefetch cannot serve: the
    # repeated statement, with a Prefetch object as the fix
    with measure() as collector:
        authors = list(Author.objects.prefetch_related("books"))
        thick = [list(a.books.filter(pages__gt=100)) for a in authors]
    assert all(len(books) == 2 for books in thick)
    (finding,) = detections(collector)
    assert isinstance(finding, RepeatFinding)
    assert finding.count == 6
    message = make_finding(finding).message
    assert 'Prefetch("books", queryset=' in message
    assert "Author.books" in message


def test_count_on_a_relation_in_a_loop() -> None:
    with measure() as collector:
        counts = [a.books.count() for a in Author.objects.all()]
    assert counts == [3] * 6
    assert labels(collector) == {(REL, "Author.books")}


def test_many_to_many_both_ways() -> None:
    with measure() as collector:
        for book in Book.objects.all():
            [tag.name for tag in book.tags.all()]
        for tag in Tag.objects.all():
            [b.title for b in tag.books.all()]
    assert labels(collector) == {(REL, "Book.tags"), (REL, "Tag.books")}


def test_prefetch_objects_fix_many_to_many() -> None:
    with measure() as collector:
        books = Book.objects.prefetch_related(
            Prefetch(
                "tags", queryset=Tag.objects.order_by("name"), to_attr="sorted_tags"
            )
        )
        names = [[t.name for t in b.sorted_tags] for b in books]
    assert len(names) == 18
    assert detections(collector) == []


def test_reverse_one_to_one_in_a_loop() -> None:
    with measure() as collector:
        bios = [a.profile.bio for a in Author.objects.all()]
    assert len(bios) == 6
    finding = _one(collector)
    assert finding.relationship == "Author.profile"
    assert finding.scalar
    with measure() as collector:
        bios = [a.profile.bio for a in Author.objects.select_related("profile")]
    assert detections(collector) == []


def test_multi_table_inheritance_child_in_a_loop() -> None:
    with measure() as collector:
        pizza = [hasattr(p, "restaurant") for p in Place.objects.all()]
    assert pizza == [False, True, False, True]
    assert labels(collector) == {(REL, "Place.restaurant")}


def test_lookups_at_different_lines_are_no_n_plus_one() -> None:
    with measure() as collector:
        first = Book.objects.get(pk=1).author.name
        second = Book.objects.get(pk=5).author.name
    assert first != second
    assert detections(collector) == []


def test_lookups_at_one_line_in_a_loop_are() -> None:
    with measure() as collector:
        names = [Book.objects.get(pk=pk).author.name for pk in (1, 4, 7)]
    assert len(names) == 3
    assert labels(collector) == {(REL, "Book.author")}


def _author_of(pk: int) -> str:
    return Book.objects.get(pk=pk).author.name


def test_one_lookup_helper_called_from_two_lines_is_no_n_plus_one() -> None:
    # the lookups share their query line but not the lines that called it
    with measure() as collector:
        first = _author_of(1)
        second = _author_of(7)
    assert first != second
    assert detections(collector) == []


def test_one_query_line_in_a_loop_with_one_row_or_more_is_one_group() -> None:
    # a pass that gets one row and one that gets several share the call path
    with measure() as collector:
        names = [
            book.author.name
            for ids in ((1,), (4, 7), (10,), (13, 16))
            for book in Book.objects.filter(pk__in=ids)
        ]
    assert len(names) == 6
    assert _one(collector).count == 6


def test_iterator_in_a_loop() -> None:
    with measure() as collector:
        names = [b.author.name for b in Book.objects.iterator(chunk_size=5)]
    assert len(names) == 18
    finding = _one(collector)
    assert finding.relationship == "Book.author"
    assert finding.parent_root == "Book"


def test_a_chain_names_the_whole_lookup() -> None:
    with measure() as collector:
        names = [b.author.publisher.name for b in Book.objects.all()]
    assert len(names) == 18
    found = {f.relationship: f for f in detections(collector)}
    assert set(found) == {"Book.author", "Author.publisher"}
    chained = found["Author.publisher"]
    assert chained.parent_root == "Book"
    assert 'Book.objects.select_related("author__publisher")' in (
        make_finding(chained).message
    )


@pytest.mark.skipif(django.VERSION < (6, 1), reason="fetch modes are Django 6.1+")
def test_fetch_peers_is_no_n_plus_one() -> None:
    with measure() as collector:
        books = Book.objects.fetch_mode(models.FETCH_PEERS)  # type: ignore[attr-defined]
        names = [b.author.name for b in books]
    assert len(names) == 18
    assert len(collector.statements) == 2
    assert detections(collector) == []


def test_writes_through_a_relation_are_no_lazy_load() -> None:
    tags = list(Tag.objects.all())
    with measure() as collector:
        for book in Book.objects.all():
            book.tags.set(tags[:2])
    assert {kind for kind, _ in labels(collector)} <= {"repeated-statement"}
    assert not any(s.lazy_load for s in collector.statements)


REPEAT = "repeated-statement"


def test_one_relation_queried_per_item_is_a_repeated_statement() -> None:
    # One author's relation queried again and again: no N+1 of the relation
    # (one parent), but the same statement per item, as with
    # Book.objects.get(author=author, pk=pk)
    author = Author.objects.get(pk=1)
    with measure() as collector:
        titles = [author.books.get(pk=pk).title for pk in (1, 2, 3) * 3]
        found = [
            author.books.filter(title=f"book 0.{i % 3}").exists() for i in range(9)
        ]
    assert len(titles) == 9
    assert all(found)
    assert {kind for kind, _ in labels(collector)} == {REPEAT}
    assert len(labels(collector)) == 2


def test_a_relation_read_again_per_parent_is_one_finding() -> None:
    with measure() as collector:
        counts = [len(a.books.all()) + a.books.count() for a in Author.objects.all()]
        # three books of each author: each author's books are counted 3 times
        again = [b.author.books.count() for b in Book.objects.all()]
    assert counts == [6] * 6
    assert again == [3] * 18
    assert labels(collector) == {(REL, "Author.books"), (REL, "Book.author")}


def _short(author: Author) -> int:
    return author.books.filter(pages__lt=100).count()


def _long(author: Author) -> int:
    return author.books.filter(pages__lt=1000).count()


def test_two_lines_counting_a_filtered_relation_are_one_repeat() -> None:
    # one statement, other values, at two lines (two SerializerMethodFields):
    # a filtered count per parent is a query of its own, the aggregate's fix
    with measure() as collector:
        counts = [_short(a) + _long(a) for a in Author.objects.all()]
    assert counts == [3] * 6
    (finding,) = detections(collector)
    assert isinstance(finding, RepeatFinding)
    assert finding.count == 12
    assert "annotate(" in make_finding(finding).message


# what the prefetch cache serves is a read of the relation (it runs nothing
# with prefetch_related("books")); a queryset built from the related manager's
# runs a query of its own, prefetched or not
SERVED = {
    "iteration": lambda a: [b.title for b in a.books.all()],
    "len": lambda a: len(a.books.all()),
    "count": lambda a: a.books.count(),
    "exists": lambda a: a.books.exists(),
    "index": lambda a: a.books.all()[0],
    "ordered-first": lambda a: a.books.first(),
    # filter(pk=...).exists() without the cache, `in` the cache with it
    "contains": lambda a: a.books.contains(Book(pk=1)),
}
OWN_QUERY = {
    "filter": lambda a: list(a.books.filter(pages__gte=0)),
    "select-related": lambda a: list(a.books.select_related("author")),
    "order-by": lambda a: list(a.books.order_by("-pk")),
    "values-list": lambda a: list(a.books.values_list("title", flat=True)),
    "get": lambda a: a.books.get(title__endswith=".0"),
    "exclude-first": lambda a: a.books.exclude(pages__lt=0).first(),
}


@pytest.mark.parametrize("read", list(SERVED), ids=list(SERVED))
def test_what_the_prefetch_cache_serves_is_a_relationship_load(read: str) -> None:
    with measure() as collector:
        for author in Author.objects.all():
            SERVED[read](author)
    assert labels(collector) == {(REL, "Author.books")}
    with measure() as collector:
        for author in Author.objects.prefetch_related("books"):
            SERVED[read](author)
    assert len(collector.statements) == 2


@pytest.mark.parametrize("read", list(OWN_QUERY), ids=list(OWN_QUERY))
def test_a_queryset_built_from_a_related_manager_is_a_query_of_its_own(
    read: str,
) -> None:
    # pretalx: schedule.talks.select_related(...) per schedule was reported
    # as "Schedule.talks was lazy-loaded" with prefetch_related("talks")
    with measure() as collector:
        for author in Author.objects.prefetch_related("books"):
            OWN_QUERY[read](author)
    assert collector.relationship_loads == []
    (finding,) = detections(collector)
    assert isinstance(finding, RepeatFinding)
    assert finding.count == 6
    assert 'Prefetch("books", queryset=' in make_finding(finding).message


def test_a_short_loop_of_related_manager_queries_is_reported() -> None:
    # three parents, below the repeat threshold of 5: reported from the
    # relationship threshold, as when it was a relationship-load
    with measure() as collector:
        for author in Author.objects.all()[:3]:
            list(author.books.order_by("-pk")[:1])
    (finding,) = detections(collector)
    assert isinstance(finding, RepeatFinding)
    assert finding.count == 3
    assert finding.through == "Author.books"
    # a filter the test repeats on one line for one parent: no loop over parents
    author = Author.objects.get(pk=1)
    with measure() as collector:
        found = [author.books.filter(pk=pk).exists() for pk in (1, 2)]
    assert all(found)
    assert detections(collector) == []


def _thin(author: Author) -> list[Book]:
    return list(author.books.filter(pages__lt=50))


def _thick(author: Author) -> list[Book]:
    return list(author.books.filter(pages__lt=5000))


def test_a_short_loop_reading_the_queryset_at_two_lines_is_reported() -> None:
    # two parents, two lines (two SerializerMethodFields) each: 4 runs, below
    # the repeat threshold, but a loop over the parents of one query
    with measure() as collector:
        sizes = [len(_thin(a)) + len(_thick(a)) for a in Author.objects.all()[:2]]
    assert sizes == [3, 3]
    (finding,) = detections(collector)
    assert isinstance(finding, RepeatFinding)
    assert finding.count == 4
    assert finding.through == "Author.books"


def test_straight_line_queries_of_parents_of_their_own_are_not_reported() -> None:
    with measure() as collector:
        first = Author.objects.get(pk=1)
        second = Author.objects.get(pk=2)
        _thick(first)
        _thick(second)
    assert detections(collector) == []


def test_the_fix_goes_on_the_query_that_loaded_the_parents() -> None:
    # pretalx: schedule.talks.select_related(...) for the schedules of an
    # event; Prefetch("talks") on the Event query would raise
    with measure() as collector:
        for publisher in Publisher.objects.all():
            for author in publisher.authors.all():
                _thick(author)
    found = [f for f in detections(collector) if isinstance(f, RepeatFinding)]
    (finding,) = found
    assert finding.through_lookup == ("Publisher", "authors__books")
    message = make_finding(finding).message
    assert "Publisher.objects.prefetch_related(" in message
    assert 'Prefetch("authors__books", queryset=' in message


def _keep_the_reviews(sender: object, **kwargs: object) -> None:
    pass


def test_the_reads_of_a_delete_through_a_related_manager_are_no_queries() -> None:
    # a receiver makes the delete collect the books (a SELECT per author): the
    # delete's bookkeeping, not a query to prefetch
    models.signals.post_delete.connect(_keep_the_reviews, sender=Book)
    try:
        authors = list(Author.objects.all())
        with measure() as collector:
            for author in authors:
                author.books.filter(pages__gt=150).delete()
    finally:
        models.signals.post_delete.disconnect(_keep_the_reviews, sender=Book)
    assert any(
        s.sql.lstrip().upper().startswith("SELECT") for s in collector.statements
    )
    assert all(s.through is None for s in collector.statements)
    assert not any(
        isinstance(f, RepeatFinding) and f.through for f in detections(collector)
    )


def test_updates_and_deletes_through_a_related_manager_are_no_loads() -> None:
    authors = list(Author.objects.all())
    with measure() as collector:
        for author in authors:
            author.books.update(pages=200)
            author.books.filter(pages__gt=1000).update(pages=0)
            author.books.filter(pages__gt=1000).delete()
    assert collector.relationship_loads == []
    assert REL not in {kind for kind, _ in labels(collector)}


def _count_the_authors_books(sender: object, instance: Book, **kwargs: object) -> None:
    instance.author.books.count()  # a receiver that reads a relation per save


@pytest.mark.parametrize("through_the_relation", [False, True])
def test_a_receiver_reads_a_relation_per_write(through_the_relation: bool) -> None:
    # The receiver's N+1 is the same whether the books are created through
    # the relation (author.books.create) or not: that write's own SELECTs
    # are no read of the relation, the receivers' are.
    authors = list(Author.objects.all())
    models.signals.post_save.connect(_count_the_authors_books, sender=Book)
    try:
        with measure() as collector:
            for author in authors:
                if through_the_relation:
                    author.books.create(title="new")
                else:
                    Book.objects.create(title="new", author=author)
    finally:
        models.signals.post_save.disconnect(_count_the_authors_books, sender=Book)
    assert labels(collector) == {(REL, "Author.books")}


def test_instances_and_querysets_still_pickle_and_copy() -> None:
    with measure():
        books = list(Book.objects.all())
        author = books[0].author
        related = author.books.all()
        loaded = pickle.loads(pickle.dumps(books))
        again = pickle.loads(pickle.dumps(related))
        clone = copy.deepcopy(books[1])
    assert [b.pk for b in loaded] == [b.pk for b in books]
    assert [b.pk for b in again] == [1, 2, 3]
    assert clone.pk == books[1].pk


def test_a_copied_prefetch_keeps_its_own_results() -> None:
    # TestCase.setUpTestData deep-copies its attributes for each test; the
    # copy of a prefetched relation must fetch into itself (django-zeal#89)
    with measure():
        author = Author.objects.prefetch_related("books").get(pk=1)
        clone = copy.deepcopy(author)
        books = [b.pk for b in clone.books.all()]
    assert books == [b.pk for b in author.books.all()] == [1, 2, 3]


def test_iterating_a_prefetch_leaves_its_filter_deferred() -> None:
    # a copy saved as a new row must not get the original row's related
    # objects: the related manager's filter stays deferred (django-zeal#90)
    with measure():
        original = Author.objects.prefetch_related("books").get(pk=1)
        assert len(list(original.books.all())) == 3
        clone = copy.deepcopy(original)
        clone.pk = None
        clone._state.adding = True
        clone.save()
        assert clone.books.count() == 0


def test_instances_are_never_compared() -> None:
    owner = Author.objects.get(pk=1)
    for i in range(3):
        Fussy.objects.create(name=f"f{i}", owner=owner)
    with measure() as collector:
        names = [f.owner.name for f in Fussy.objects.all()]
        fussies = [len(a.fussies.all()) for a in Author.objects.all()]
    assert names == ["author 0"] * 3
    assert fussies == [3, 0, 0, 0, 0, 0]
    assert labels(collector) == {(REL, "Fussy.owner"), (REL, "Author.fussies")}


def test_generic_relation_in_a_loop() -> None:
    from django.contrib.contenttypes.models import ContentType

    from .library.models import Bookmark

    book_type = ContentType.objects.get_for_model(Book)
    Bookmark.objects.bulk_create(
        [Bookmark(content_type=book_type, object_id=pk) for pk in range(1, 7)]
    )
    with measure() as collector:
        counts = [len(b.bookmarks.all()) for b in Book.objects.all()]
    assert sum(counts) == 6
    assert labels(collector) == {(REL, "Book.bookmarks")}
    with measure() as collector:
        books = Book.objects.prefetch_related("bookmarks")
        counts = [len(b.bookmarks.all()) for b in books]
    assert detections(collector) == []


def test_async_manager_methods_stay_coroutine_functions() -> None:
    import inspect

    author = Author.objects.get(pk=1)
    for name in ("aadd", "aset", "acreate", "aget_or_create"):
        assert inspect.iscoroutinefunction(getattr(author.books, name)), name
    book = Book.objects.get(pk=1)
    assert inspect.iscoroutinefunction(book.tags.aset)
    assert getattr(author.books.create, "alters_data", False)


def test_generic_foreign_key_in_a_loop() -> None:
    from django.contrib.contenttypes.models import ContentType

    from .library.models import Bookmark

    book_type = ContentType.objects.get_for_model(Book)
    Bookmark.objects.bulk_create(
        [Bookmark(content_type=book_type, object_id=pk) for pk in range(1, 7)]
    )
    ContentType.objects.clear_cache()
    with measure() as collector:
        titles = [m.target.title for m in Bookmark.objects.all()]
    assert len(titles) == 6
    (finding,) = detections(collector)
    assert isinstance(finding, RelationshipFinding)
    assert finding.relationship == "Bookmark.target"
    assert finding.count == 6
    assert (
        'Bookmark.objects.prefetch_related("target")' in make_finding(finding).message
    )
    with measure() as collector:
        titles = [m.target.title for m in Bookmark.objects.prefetch_related("target")]
    assert detections(collector) == []


def test_a_load_below_select_related_names_the_whole_lookup() -> None:
    with measure() as collector:
        books = Book.objects.select_related("author")
        names = [b.author.publisher.name for b in books]
    assert len(names) == 18
    finding = _one(collector)
    assert finding.relationship == "Author.publisher"
    assert finding.parent_root == "Book"
    assert finding.parent_path == (("Book.author", True),)
    assert 'Book.objects.select_related("author__publisher")' in (
        make_finding(finding).message
    )


def test_a_load_below_a_reverse_one_to_one_select_related() -> None:
    with measure() as collector:
        authors = Author.objects.select_related("profile")
        names = [a.profile.author.publisher.name for a in authors]
    assert len(names) == 6
    finding = _one(collector)
    assert finding.relationship == "Author.publisher"


def test_a_cached_generic_target_is_read_as_django_reads_it() -> None:
    from .library.models import Bookmark

    # a cached None for a content type that does not exist: Django returns
    # the None without looking the content type up
    bookmark = Bookmark(content_type_id=987654, object_id=1)
    Bookmark._meta.get_field("target").set_cached_value(bookmark, None)
    with measure() as collector:
        assert bookmark.target is None
    assert collector.statements == []
