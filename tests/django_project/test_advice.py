"""The code that a finding suggests runs, on models without a related_name."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest
from django.db import connection, models
from django.db.models import Avg, Count, Max, Min, Prefetch, Q, Sum, Window
from django.db.models.functions import Coalesce, Lower, RowNumber
from django.test.utils import isolate_apps

from pytest_queryguard.detectors import RelationshipFinding
from pytest_queryguard.messages import make_finding

from .helpers import detections, measure
from .library.models import Author, AuthorProfile, Book, Bookmark, Restaurant

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.allow_nplusone]


@pytest.fixture
def tables() -> Iterator[dict[str, Any]]:
    """Topic (a tree), Post (its reverse name is not its accessor) and Mark."""
    with isolate_apps("tests.django_project.library"):

        class Topic(models.Model):
            parent = models.ForeignKey("self", models.CASCADE, null=True)

            class Meta:
                app_label = "library"

        class Post(models.Model):
            topic = models.ForeignKey(
                Topic, models.CASCADE, related_name="posts", related_query_name="entry"
            )
            views = models.IntegerField(default=1)

            class Meta:
                app_label = "library"

        class Mark(models.Model):
            post = models.ForeignKey(Post, models.CASCADE)
            topics = models.ManyToManyField(Topic)
            stars = models.IntegerField(default=2)

            class Meta:
                app_label = "library"

        class Card(models.Model):
            post = models.OneToOneField(
                Post, models.CASCADE, related_name="card", related_query_name="ticket"
            )
            text = models.TextField(default="t")
            topic = models.ForeignKey(Topic, models.CASCADE, related_name="+")

            class Meta:
                app_label = "library"

        made = [Topic, Post, Mark, Card]
        with connection.schema_editor() as editor:
            for model in made:
                editor.create_model(model)
        try:
            parent = None
            for _ in range(5):
                parent = Topic.objects.create(parent=parent)
                for _ in range(2):
                    post = Post.objects.create(topic=parent)
                    Mark.objects.create(post=post).topics.add(parent)
                    Card.objects.create(post=post, topic=parent)
            yield {model.__name__: model for model in made}
        finally:
            with connection.schema_editor() as editor:
                for model in reversed(made):
                    editor.delete_model(model)


AGGREGATES = {"Count": Count, "Sum": Sum, "Avg": Avg, "Min": Min, "Max": Max}


def _suggested(message: str) -> list[str]:
    return re.findall(r"\w+\.objects\.annotate\(.*\)", message)


@pytest.mark.parametrize("name", ["post_mark", "topic_posts", "topic_marks", "m2m"])
def test_the_suggested_count_runs(tables: dict[str, Any], name: str) -> None:
    owner, accessor = {
        "post_mark": ("Post", "mark_set"),
        "topic_posts": ("Topic", "posts"),
        "topic_marks": ("Topic", "mark_set"),
        "m2m": ("Mark", "topics"),
    }[name]
    model = tables[owner]
    with measure() as collector:
        counts = {o.pk: getattr(o, accessor).count() for o in model.objects.all()}
    (finding,) = detections(collector)
    (snippet,) = _suggested(make_finding(finding).message)
    rows = eval(snippet, {**tables, **AGGREGATES})
    assert {row.pk: row.n for row in rows} == counts


@pytest.mark.parametrize("function", ["Sum", "Avg", "Min", "Max"])
def test_the_suggested_aggregate_runs(tables: dict[str, Any], function: str) -> None:
    aggregate = AGGREGATES[function]
    with measure() as collector:
        wanted = {
            topic.pk: topic.posts.aggregate(n=aggregate("views"))["n"]
            for topic in tables["Topic"].objects.all()
        }
    (finding,) = detections(collector)
    message = make_finding(finding).message
    (snippet,) = _suggested(message)
    assert "prefetch_related" not in message
    rows = eval(snippet.replace("<field>", "views"), {**tables, **AGGREGATES})
    assert {row.pk: row.n for row in rows} == wanted


@pytest.mark.parametrize(
    "aggregate",
    [Count("views", distinct=True), Count("views"), Sum("views", distinct=True)],
)
def test_other_numbers_get_no_snippet_with_another_answer(
    tables: dict[str, Any], aggregate: Any
) -> None:
    with measure() as collector:
        for topic in tables["Topic"].objects.all():
            topic.posts.aggregate(n=aggregate)
    (finding,) = detections(collector)
    assert _suggested(make_finding(finding).message) == []


def test_an_aggregate_with_a_default_is_not_prefetched(tables: dict[str, Any]) -> None:
    # aggregate() runs a query also after prefetch_related()
    with measure() as collector:
        for topic in tables["Topic"].objects.prefetch_related("posts"):
            topic.posts.aggregate(n=Coalesce(Sum("views"), 0))
    (finding,) = detections(collector)
    message = make_finding(finding).message
    assert "prefetch_related" not in message
    assert "annotate the query that" in message


@pytest.mark.parametrize("total", [Sum("pk"), Coalesce(Sum("pk"), 0)])
def test_an_aggregate_per_node_of_a_tree_is_not_prefetched(
    tables: dict[str, Any], total: Any
) -> None:
    def walk(topic: Any) -> None:
        topic.topic_set.aggregate(n=total)
        for child in topic.topic_set.all():
            walk(child)

    with measure() as collector:
        walk(tables["Topic"].objects.get(parent=None))
    messages = [
        make_finding(finding).message
        for finding in detections(collector)
        if "SUM(" in (getattr(finding, "sample_sql", None) or "").upper()
    ]
    assert messages
    for message in messages:
        assert "prefetch_related" not in message
        assert "annotate" in message


def test_a_sum_below_another_relation_is_annotated_on_its_own_model(
    tables: dict[str, Any],
) -> None:
    with measure() as collector:
        wanted = {
            post.pk: post.mark_set.aggregate(n=Sum("stars"))["n"]
            for topic in tables["Topic"].objects.prefetch_related("posts")
            for post in topic.posts.all()
        }
    (finding,) = detections(collector)
    (snippet,) = _suggested(make_finding(finding).message)
    rows = eval(snippet.replace("<field>", "stars"), {**tables, "Sum": Sum})
    assert {row.pk: row.n for row in rows} == wanted


def test_a_count_below_another_relation_is_not_annotated_on_the_first_model(
    tables: dict[str, Any],
) -> None:
    # Topic.objects.annotate(n=Count("entry__mark")) counts per topic, not post
    with measure() as collector:
        for topic in tables["Topic"].objects.all():
            for post in topic.posts.all():
                post.mark_set.count()
    (finding,) = [f for f in detections(collector) if "mark_set" in str(f)]
    message = make_finding(finding).message
    assert _suggested(message) == []
    assert 'Topic.objects.prefetch_related("posts__mark_set")' in message


@pytest.mark.parametrize(
    "sql",
    [
        '/* f(x) */ SELECT SUM("p"."views") FROM "p" WHERE "p"."topic_id" = %s',
        '(SELECT SUM("p"."views") FROM "p" WHERE "p"."topic_id" = %s)',
    ],
)
def test_the_aggregate_is_read_behind_a_comment_or_a_bracket(sql: str) -> None:
    finding = RelationshipFinding(
        "Topic.posts", 6, None, sql, orm="django", query_name="entry"
    )
    message = make_finding(finding).message
    assert 'Topic.objects.annotate(n=Sum("entry__<field>"))' in message


def test_the_levels_of_a_tree_run(tables: dict[str, Any]) -> None:
    topic_class = tables["Topic"]

    def walk(topic: Any) -> int:
        return 1 + sum(walk(child) for child in topic.topic_set.all())

    with measure() as collector:
        assert walk(topic_class.objects.get(parent=None)) == 5
    (finding,) = detections(collector)
    message = make_finding(finding).message
    (snippet,) = re.findall(r'Topic\.objects\.\w+\("\w+__\w+"\)', message)
    assert len(eval(snippet, tables)) == 5


def test_the_counts_of_ranges_run(tables: dict[str, Any]) -> None:
    model = tables["Post"]
    with measure() as collector:
        for i in range(6):
            model.objects.filter(views__gte=i, views__lt=i + 1).count()
    (finding,) = detections(collector)
    message = make_finding(finding).message
    (snippet,) = re.findall(r"Model\.objects\.aggregate\(.*\)\)", message, re.DOTALL)
    snippet = snippet.replace("Q(...)", "Q(views__gte=1, views__lt=2)", 1)
    snippet = snippet.replace("Q(...)", "Q(views__gte=2, views__lt=3)", 1)
    assert eval(snippet, {"Model": model, "Count": Count, "Q": Q}) == {"a": 10, "b": 0}


@pytest.mark.parametrize("name", ["Count", "Sum"])
@pytest.mark.parametrize("distinct", [True, False])
def test_the_aggregates_of_ranges_run(
    tables: dict[str, Any], name: str, distinct: bool
) -> None:
    model, function = tables["Post"], AGGREGATES[name]
    with measure() as collector:
        wanted = [
            model.objects.filter(pk__gt=i).aggregate(
                n=function("views", distinct=distinct)
            )["n"]
            for i in range(6)
        ]
    (finding,) = detections(collector)
    message = make_finding(finding).message
    (snippet,) = re.findall(r"Model\.objects\.aggregate\(.*\)\)", message, re.DOTALL)
    snippet = snippet.replace('"value"', '"views"')
    for i in range(2):
        snippet = snippet.replace("Q(...)", f"Q(pk__gt={i})", 1)
    row = eval(snippet, {"Model": model, **AGGREGATES, "Q": Q})
    assert [row["a"], row["b"]] == wanted[:2]


def test_an_annotated_queryset_of_a_relation_is_prefetched(
    tables: dict[str, Any],
) -> None:
    def counted(marks: Any) -> Any:
        return marks.annotate(n=Count("post__mark")).order_by("pk")

    topics = tables["Topic"].objects
    with measure() as collector:
        wanted = {
            topic.pk: [(mark.pk, mark.n) for mark in counted(topic.mark_set)]
            for topic in topics.all()
        }
    (finding,) = detections(collector)
    message = make_finding(finding).message
    code = message[message.index("Topic.objects.") : message.index(", or query")]
    code = "".join(line.strip() for line in code.splitlines())
    code = code.replace("queryset=...", "queryset=marks").replace('"..."', '"counted"')
    scope = {**tables, "Prefetch": Prefetch, "marks": counted(tables["Mark"].objects)}
    rows = eval(code, scope)
    assert {r.pk: [(m.pk, m.n) for m in r.counted] for r in rows} == wanted
    assert any(wanted.values())


@pytest.mark.usefixtures("seeded")
def test_the_first_row_of_each_key_is_numbered() -> None:
    authors = [author.pk for author in Author.objects.all()]
    with measure() as collector:
        wanted = {
            key: Book.objects.filter(author_id=key).order_by("-pk").first()
            for key in authors
        }
    (finding,) = detections(collector)
    message = make_finding(finding).message
    assert "in_bulk" not in message
    code = message[
        message.index("Model.objects.annotate") : message.index("\n       (")
    ]
    code = "".join(line.strip() for line in code.splitlines())
    code = code.replace('"key"', '"author_id"').replace('"-day"', '"-pk"')
    scope = {"Model": Book, "Window": Window, "RowNumber": RowNumber, "keys": authors}
    rows = eval(code.replace("key__in", "author_id__in"), scope)
    assert {row.author_id: row for row in rows} == wanted
    assert len(rows) == len(authors)


@pytest.mark.usefixtures("seeded")
def test_the_key_among_several_filters_is_named() -> None:
    authors = [author.pk for author in Author.objects.all()]
    books = Book.objects.filter(pages__gte=0, title__isnull=False)
    with measure() as collector:
        wanted = {
            key: books.filter(author_id=key).order_by("-pk").first() for key in authors
        }
    (finding,) = detections(collector)
    message = make_finding(finding).message
    assert "the key is library_book.author_id: keep the other conditions" in message
    code = message[
        message.index("Model.objects.annotate") : message.index("\n       (")
    ]
    code = "".join(line.strip() for line in code.splitlines())
    code = code.replace('"key"', '"author_id"').replace('"-day"', '"-pk"')
    code = code.replace("key__in=keys", "author_id__in=keys, pages__gte=0")
    scope = {"Model": Book, "Window": Window, "RowNumber": RowNumber, "keys": authors}
    assert {row.author_id: row for row in eval(code, scope)} == wanted
    with measure() as collector:
        counts = {key: books.filter(author_id=key).count() for key in authors}
        for key in authors:
            list(books.filter(author_id=key))
    messages = [make_finding(f).message for f in detections(collector)]
    assert len(messages) == 2
    for message in messages:
        assert message.count("the key is") == 1
        assert "library_book.author_id: keep the other conditions" in message
    grouped = books.filter(author__in=authors).values("author").annotate(n=Count("pk"))
    found = {row["author"]: row["n"] for row in grouped}
    assert {key: found.get(key, 0) for key in authors} == counts


def test_the_suggested_prefetch_of_a_sliced_queryset_runs(
    tables: dict[str, Any],
) -> None:
    with measure() as collector:
        wanted = {
            topic.pk: [topic.posts.order_by("-pk").first()]
            for topic in tables["Topic"].objects.all()
        }
    (finding,) = detections(collector)
    message = make_finding(finding).message
    code = message[message.index("Topic.objects.") : message.index(", or query")]
    code = "".join(line.strip() for line in code.splitlines())
    code = code.replace("queryset=...", "queryset=posts").replace('"..."', '"latest"')
    posts = tables["Post"].objects.order_by("-pk")[:1]
    rows = eval(code, {**tables, "Prefetch": Prefetch, "posts": posts})
    assert {row.pk: row.latest for row in rows} == wanted


@pytest.mark.parametrize("start", ["Post", "Mark", "selected"])
def test_a_reverse_one_to_one_with_another_query_name_runs(
    tables: dict[str, Any], start: str
) -> None:
    # select_related("card") is a FieldError there, prefetch_related("card") is not
    if start == "Post":
        rows, read = tables["Post"].objects.all(), lambda post: post.card.text
    elif start == "Mark":
        rows = tables["Mark"].objects.select_related("post")
        read = lambda mark: mark.post.card.text
    else:
        rows = tables["Post"].objects.select_related("ticket")
        read = lambda post: post.card.topic.parent_id
    with measure() as collector:
        wanted = [read(row) for row in rows]
    messages = [make_finding(f).message for f in detections(collector)]
    assert messages
    for message in messages:
        (snippet,) = re.findall(r"\w+\.objects\.\w+_related\(.*\)", message)
        with measure() as collector:
            assert [read(row) for row in eval(snippet, tables)] == wanted
        assert detections(collector) == []


@pytest.mark.parametrize(
    ("queryset", "fixed"),
    [("defer", ("defer", "topic")), ("only", ("only", "views", "topic"))],
)
def test_the_fix_of_a_deferred_field_can_be_followed(
    tables: dict[str, Any], queryset: str, fixed: tuple[str, ...]
) -> None:
    posts = tables["Post"].objects
    first = {"defer": ("topic", "views"), "only": ("topic",)}[queryset]
    with measure() as collector:
        wanted = [post.views for post in getattr(posts, queryset)(*first)]
    (finding,) = detections(collector)
    message = " ".join(make_finding(finding).message.split())
    assert 'leave "views" out of .defer(), or add it to .only()' in message
    assert "..." not in message
    method, *names = fixed
    with measure() as collector:
        assert [post.views for post in getattr(posts, method)(*names)] == wanted
    assert detections(collector) == []


def test_bulk_create_is_not_promised_for_multi_table_inheritance() -> None:
    with measure() as collector:
        for number in range(6):
            Restaurant.objects.create(name=str(number))
    with pytest.raises(ValueError, match="multi-table inherited"):
        Restaurant.objects.bulk_create([Restaurant(name="a"), Restaurant(name="b")])
    for finding in detections(collector, write_loop_threshold=5):
        message = make_finding(finding).message
        assert "not for a model with multi-table inheritance" in message


@pytest.mark.usefixtures("seeded")
@pytest.mark.parametrize("name", ["pk", "one-to-one", "constraint"])
def test_a_lookup_of_one_row_with_an_order_is_no_first_row_of_a_key(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Meta.ordering and .filter(pk=pk).first()
    if name == "constraint":
        unique = models.UniqueConstraint(fields=["author"], name="one_book")
        monkeypatch.setattr(Book._meta, "constraints", [unique])
    rows = {
        "pk": Book.objects.order_by("title"),
        "one-to-one": AuthorProfile.objects.order_by("bio"),
        "constraint": Book.objects.order_by("title"),
    }[name]
    column = "pk" if name == "pk" else "author"
    with measure() as collector:
        for value in range(1, 7):
            rows.filter(**{column: value}).first()
    (finding,) = detections(collector)
    message = make_finding(finding).message
    assert "RowNumber" not in message
    assert "in_bulk(ids)" in message


def test_the_first_row_of_a_key_that_no_model_has_is_numbered_in_sql(
    tables: dict[str, Any],
) -> None:
    posts = tables["Post"].objects  # not in the registry, as a table of raw SQL
    with measure() as collector:
        wanted = [
            posts.filter(topic=topic).order_by("-views", "pk").first()
            for topic in range(1, 7)
        ]
    (finding,) = detections(collector)
    message = make_finding(finding).message
    assert "in_bulk" not in message
    code = " ".join(message[message.index("SELECT * FROM") :].split())
    code = code[: code.index(" (rn <= 1")]
    table = connection.ops.quote_name(tables["Post"]._meta.db_table)
    code = code.replace("SELECT ...,", f"SELECT {table}.*,")
    code = code.replace("FROM ...", f"FROM {table}")
    code = code.replace("IN (...)", "IN (1, 2, 3, 4, 5, 6)")
    with connection.cursor() as cursor:
        cursor.execute(code)
        assert cursor.description is not None
        place = [column[0] for column in cursor.description].index("id")
        found = {row[place] for row in cursor.fetchall()}
    assert found == {post.pk for post in wanted if post is not None}
    assert found


@pytest.mark.usefixtures("seeded")
@pytest.mark.parametrize(
    ("expressions", "rows"),
    [
        ((models.F("author"), Lower("title")), True),
        ((models.F("author").desc(),), False),
    ],
)
def test_a_key_of_expressions_is_unique_only_for_the_column_alone(
    expressions: tuple[Any, ...], rows: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    unique = models.UniqueConstraint(*expressions, name="u")
    monkeypatch.setattr(Book._meta, "constraints", [unique])
    with measure() as collector:
        for value in range(1, 7):
            Book.objects.filter(author=value).order_by("title").first()
    (finding,) = detections(collector)
    assert ("RowNumber" in make_finding(finding).message) is rows


def _loaders(message: str) -> list[str]:
    return re.findall(r"\w+\.objects\.(?:select|prefetch)_related\(.*\)", message)


def _mark_posts(query: Any) -> None:
    for topic in query:
        for mark in topic.mark_set.all():
            assert mark.post.views == 1


@pytest.mark.parametrize("wrapped", [False, True])
def test_a_relation_of_prefetched_rows_is_added_to_the_prefetch(
    tables: dict[str, Any], wrapped: bool
) -> None:
    topics = tables["Topic"].objects
    lookup = Prefetch("mark_set") if wrapped else "mark_set"
    with measure() as collector:
        _mark_posts(topics.prefetch_related(lookup))
    (finding,) = detections(collector)
    message = make_finding(finding).message
    assert _loaders(message) == ['Topic.objects.prefetch_related("mark_set__post")']
    # FETCH_PEERS of the topics does not reach the rows of a prefetch
    assert "FETCH_PEERS" not in message
    with measure() as collector:
        _mark_posts(eval(_loaders(message)[0], dict(tables)))
    assert len(collector.statements) == 3


def test_a_relation_of_the_rows_of_a_prefetch_queryset_is_added_to_it(
    tables: dict[str, Any],
) -> None:
    # the query of the marks is in the code: name that one
    marks = tables["Mark"].objects.order_by("pk")
    with measure() as collector:
        _mark_posts(
            tables["Topic"].objects.prefetch_related(
                Prefetch("mark_set", queryset=marks)
            ),
        )
    (finding,) = detections(collector)
    message = make_finding(finding).message
    assert _loaders(message) == ['Mark.objects.select_related("post")']


def test_the_rows_of_a_prefetch_to_an_attribute_keep_their_own_query(
    tables: dict[str, Any],
) -> None:
    # "mark_set__post" would load other instances than the ones in topic.marks
    with measure() as collector:
        for topic in tables["Topic"].objects.prefetch_related(
            Prefetch("mark_set", to_attr="marks")
        ):
            for mark in topic.marks:
                assert mark.post.views == 1
    (finding,) = detections(collector)
    message = make_finding(finding).message
    assert _loaders(message) == ['Mark.objects.select_related("post")']


def test_a_relation_behind_a_joined_one_of_prefetched_rows(
    tables: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # the default manager of the prefetched model joins the post itself
    manager = type(tables["Mark"]._base_manager)
    plain = manager.get_queryset

    def get_queryset(self: Any) -> Any:
        found = plain(self)
        return found.select_related("post") if found.model is tables["Mark"] else found

    monkeypatch.setattr(manager, "get_queryset", get_queryset)

    def walk(topics: Any) -> None:
        for topic in topics:
            for mark in topic.mark_set.all():
                assert mark.post.topic.pk

    with measure() as collector:
        walk(tables["Topic"].objects.prefetch_related("mark_set"))
    (finding,) = detections(collector)
    (snippet,) = _loaders(make_finding(finding).message)
    assert snippet == 'Topic.objects.prefetch_related("mark_set__post__topic")'
    with measure() as collector:
        walk(eval(snippet, dict(tables)))
    assert not detections(collector)


@pytest.mark.parametrize(
    ("lookup", "read", "fixed"),
    [
        # two levels, a many-to-many, a reverse and a forward one-to-one or key
        ("posts__mark_set", "topics", "posts__mark_set__topics"),
        ("posts__card", "topic", "posts__card__topic"),
        ("mark_set__post", "topic", "mark_set__post__topic"),
    ],
)
def test_the_way_through_several_prefetches_is_named(
    tables: dict[str, Any], lookup: str, read: str, fixed: str
) -> None:
    def walk(rows: Any) -> None:
        for step in lookup.split("__"):
            rows = [
                child
                for row in rows
                for child in (
                    getattr(row, step).all()
                    if hasattr(getattr(row, step), "all")
                    else [getattr(row, step)]
                )
            ]
        for row in rows:
            row._state.fields_cache.pop(read, None)
            related = getattr(row, read)
            if hasattr(related, "all"):
                list(related.all())

    with measure() as collector:
        walk(tables["Topic"].objects.prefetch_related(lookup))
    found = [f for f in detections(collector) if isinstance(f, RelationshipFinding)]
    (snippet,) = _loaders(make_finding(found[0]).message)
    assert snippet == f'Topic.objects.prefetch_related("{fixed}")'
    list(eval(snippet, dict(tables)))


def test_the_queries_of_another_model_during_a_prefetch_keep_their_own(
    tables: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    kept: list[Any] = []

    def from_db(cls: Any, *args: Any, **kwargs: Any) -> Any:
        if not kept:
            kept.extend(tables["Post"].objects.all())
        return super(tables["Mark"], cls).from_db(*args, **kwargs)

    monkeypatch.setattr(tables["Mark"], "from_db", classmethod(from_db), raising=False)
    with measure() as collector:
        list(tables["Topic"].objects.prefetch_related("mark_set"))
        for post in kept:
            assert post.topic.pk
    (finding,) = detections(collector)
    assert _loaders(make_finding(finding).message) == [
        'Post.objects.select_related("topic")'
    ]


def test_a_generic_foreign_key_may_lead_to_other_models() -> None:
    author = Author.objects.create(name="a")
    for title in "xyz":
        Bookmark.objects.create(target=Book.objects.create(title=title, author=author))
    with measure() as collector:
        for bookmark in Bookmark.objects.prefetch_related("target"):
            assert bookmark.target.author.name == "a"
    (finding,) = detections(collector)
    # "target__author" fails when a target has no author
    assert _loaders(make_finding(finding).message) == [
        'Book.objects.select_related("author")'
    ]


def test_the_rows_of_a_generic_relation_are_reached_through_it() -> None:
    author = Author.objects.create(name="a")
    for title in "xyz":
        Bookmark.objects.create(target=Book.objects.create(title=title, author=author))
    with measure() as collector:
        for book in Book.objects.prefetch_related("bookmarks"):
            for bookmark in book.bookmarks.all():
                assert bookmark.content_type.pk
    (finding,) = detections(collector)
    (snippet,) = _loaders(make_finding(finding).message)
    assert snippet == 'Book.objects.prefetch_related("bookmarks__content_type")'
    assert len(eval(snippet, {"Book": Book})) == 3
