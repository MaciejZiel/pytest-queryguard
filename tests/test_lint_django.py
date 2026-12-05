"""The static check on Django code, with models written out by hand.

``lint_django`` reads these from ``_meta``; its own tests, with Django, are in
tests/django_project/test_lint.py. These run without Django installed.
"""

from __future__ import annotations

import textwrap

import pytest

from pytest_queryguard import lint
from pytest_queryguard.lint import Loads, MappedClass, Models, Relationship

M = "library.models"


def _rel(
    key: str,
    target: str,
    *,
    scalar: bool = True,
    manager: bool = False,
    query_name: str = "",
    back: str = "",
) -> Relationship:
    full = f"{M}.{target}" if target else ""
    return Relationship(key, True, scalar, full, manager, query_name, back)


def _model(
    name: str,
    *relationships: Relationship,
    managers: dict[str, Loads] | None = None,
    default_loads: Loads | None = None,
    base_loads: Loads | None = None,
) -> MappedClass:
    rels = {r.key: r for r in relationships}
    return MappedClass(
        name=name,
        full=f"{M}.{name}",
        relationships=rels,
        attributes=frozenset({"id", *rels}),
        django=True,
        managers={"objects": Loads(), "_default_manager": Loads()}
        if managers is None
        else managers,
        default_loads=default_loads or Loads(),
        base_loads=base_loads or Loads(),
    )


@pytest.fixture(scope="module")
def models() -> Models:
    found = Models()
    for cls in (
        _model(
            "Publisher",
            _rel("authors", "Author", scalar=False, manager=True, back="publisher"),
        ),
        _model(
            "Author",
            _rel("publisher", "Publisher"),
            _rel("books", "Book", scalar=False, manager=True, back="author"),
            # a reverse one-to-one with related_query_name="prof"
            _rel("profile", "AuthorProfile", query_name="prof", back="author"),
            _rel("notes", "Note", scalar=False, manager=True, back="author"),
        ),
        _model("AuthorProfile", _rel("author", "Author", back="profile")),
        # the default manager prefetches the labels of every note
        _model(
            "Note",
            _rel("author", "Author"),
            _rel("labels", "Label", scalar=False, manager=True),
            default_loads=Loads(prefetch=frozenset({("labels",)})),
        ),
        _model("Label"),
        # the base manager (Meta.base_manager_name) selects the publisher
        _model(
            "Editor",
            _rel("publisher", "Publisher"),
            base_loads=Loads(select=frozenset({("publisher",)})),
        ),
        _model("Edition", _rel("editor", "Editor")),
        _model("Tag", _rel("books", "Book", scalar=False, manager=True)),
        _model(
            "Book",
            _rel("author", "Author"),
            _rel("tags", "Tag", scalar=False, manager=True),
            _rel("reviews", "Review", scalar=False, manager=True),
        ),
        _model("Review", _rel("book", "Book")),
        # a GenericForeignKey: one object of any model
        _model("Bookmark", _rel("target", "", scalar=False)),
        # managers whose queryset loads something, or nothing
        _model(
            "Shelf",
            _rel("owner", "Author"),
            _rel("books", "Book", scalar=False, manager=True),
            managers={
                "objects": Loads(select=frozenset({("owner",)})),
                "plain": Loads(),
                "everything": Loads(everything=True),
            },
        ),
    ):
        found.add(cls)
    return found


HEADER = f"""\
from django.db.models import Prefetch, prefetch_related_objects
from sqlalchemy import select
from {M} import Author, AuthorProfile, Book, Bookmark, Edition, Publisher, Shelf
"""


def findings(models: Models, code: str) -> list[lint.Finding]:
    return lint.lint_source(HEADER + textwrap.dedent(code), "views.py", models)


def found(models: Models, code: str) -> list[str]:
    return [f.relationship for f in findings(models, code)]


# --- what is reported ---


@pytest.mark.parametrize(
    "query",
    [
        "Book.objects.all()",
        "Book.objects.filter(pages__gt=1)",
        "Book.objects.exclude(pages=0).order_by('id')",
        "Book.objects.order_by('-id').distinct()",
        "Book.objects.annotate(n=Count('tags')).only('title')",
        "Book.objects.all()[:10]",
        "Book.objects.iterator(chunk_size=100)",
        "Book._default_manager.filter(pages=1)",
        "list(Book.objects.all())",
        "sorted(Book.objects.filter(pages=1), key=len)",
        "enumerate(Book.objects.all())",
    ],
)
def test_a_foreign_key_read_in_a_loop_over_a_queryset(
    models: Models, query: str
) -> None:
    target = "i, b" if query.startswith("enumerate") else "b"
    code = f"for {target} in {query}:\n    print(b.title, b.author.name)\n"
    assert found(models, code) == ["Book.author"]


def test_the_finding_has_the_lines_and_the_django_fix(models: Models) -> None:
    code = """
    def titles():
        books = Book.objects.filter(pages__gt=1)
        return [(b.title, b.author.name) for b in books]
    """
    (finding,) = findings(models, code)
    assert finding.function == "titles"
    assert (finding.line, finding.column) == (7, 25)
    assert (finding.loop_line, finding.query_line) == (7, 6)
    assert finding.root == "Book"
    assert finding.fix == 'Book.objects.select_related("author")'
    assert finding.to_json()["fix"] == 'Book.objects.select_related("author")'


@pytest.mark.parametrize(
    "read",
    [
        "b.tags.all()",
        "b.tags.count()",
        "b.tags.exists()",
        "len(b.tags.all())",
        "[t.id for t in b.tags.all()]",
        "b.tags.all()[0]",
        "b.tags.all().count()",
    ],
)
def test_a_related_manager_read_in_a_loop(models: Models, read: str) -> None:
    code = f"for b in Book.objects.all():\n    print({read})\n"
    (finding,) = findings(models, code)
    assert finding.relationship == "Book.tags"
    assert finding.fix == 'Book.objects.prefetch_related("tags")'


def test_a_nested_loop_over_a_related_manager(models: Models) -> None:
    code = """
    for a in Author.objects.all():
        for b in a.books.all():
            print(b.reviews.count(), b.author.name)
    """
    result = findings(models, code)
    # b.author is the author of the outer loop: Django sets it with the books
    assert [f.labels for f in result] == [
        ["Author.books"],
        ["Author.books", "Book.reviews"],
    ]
    assert [f.fix for f in result] == [
        'Author.objects.prefetch_related("books")',
        'Author.objects.prefetch_related("books__reviews")',
    ]


@pytest.mark.parametrize(
    "code",
    [
        # the object a relation was just followed from (Django sets it)
        (
            "for a in Author.objects.prefetch_related('books'):\n"
            "    for b in a.books.all():\n        b.author.name\n"
        ),
        (
            "for p in AuthorProfile.objects.select_related('author'):\n"
            "    p.author.profile\n"
        ),
        "for a in Author.objects.prefetch_related('profile'):\n    a.profile.author\n",
        (
            "for a in Author.objects.prefetch_related('books'):\n"
            "    for b in a.books.all():\n        for x in b.author.books.all():\n"
            "            x.id\n"
        ),
        # the relation set by hand on each object, in the loop or before it
        (
            "authors = Author.objects.in_bulk()\nfor b in Book.objects.all():\n"
            "    b.author = authors[b.author_id]\n    b.author.name\n"
        ),
        (
            "def view():\n    books = list(Book.objects.all())\n"
            "    for b in books:\n        b.author = lookup(b)\n"
            "    return [b.author.name for b in books]\n"
        ),
        # prefetch_related_objects() in a helper, or a helper given the list
        (
            "def attach(objs):\n    prefetch_related_objects(objs, 'author')\n"
            "def view():\n    books = list(Book.objects.all())\n    attach(books)\n"
            "    for b in books:\n        b.author.name\n"
        ),
        (
            "def view():\n    books = list(Book.objects.all())\n"
            "    load_authors(books)\n    for b in books:\n        b.author.name\n"
        ),
        # loaded by the manager of the objects on the way
        (
            "for a in Author.objects.prefetch_related('notes'):\n"
            "    for n in a.notes.all():\n        n.labels.all()\n"
        ),
        # select_related() takes the query name of a reverse one-to-one
        "for a in Author.objects.select_related('prof'):\n    a.profile.id\n",
        # a name assigned in the function or the module: not the model
        (
            "def migrate(apps):\n    Book = apps.get_model('library', 'Book')\n"
            "    for b in Book.objects.all():\n        b.author\n"
        ),
        "Book = make_book_class()\nfor b in Book.objects.all():\n    b.author\n",
    ],
)
def test_review_regressions_not_reported(models: Models, code: str) -> None:
    assert found(models, code) == []


def test_review_regressions_still_reported(models: Models) -> None:
    # reading past the way back, a relation of the other loop's object
    code = """
    for a in Author.objects.all():
        for b in a.books.all():
            b.tags.all()
    """
    assert found(models, code) == ["Author.books", "Book.tags"]
    # the editor per row, but not its publisher: the base manager selects it
    code = "for e in Edition.objects.all():\n    e.editor.publisher.name\n"
    assert found(models, code) == ["Edition.editor"]
    # a relation joined by select_related() does not use its base manager
    code = """
    for e in Edition.objects.select_related('editor'):
        e.editor.publisher.name
    """
    (finding,) = findings(models, code)
    assert finding.fix == 'Edition.objects.select_related("editor__publisher")'
    # the fix of a reverse one-to-one names its query name
    (finding,) = findings(models, "for a in Author.objects.all():\n    a.profile\n")
    assert finding.fix == 'Author.objects.select_related("prof")'
    code = "for p in AuthorProfile.objects.all():\n    p.author.profile.id\n"
    (finding,) = findings(models, code)
    assert finding.labels == ["AuthorProfile.author"]  # the profile is p itself
    code = "for b in Book.objects.select_related('author'):\n    b.author.profile\n"
    (finding,) = findings(models, code)
    assert finding.fix == 'Book.objects.select_related("author__prof")'
    # prefetch_related() takes the accessor
    code = "for b in Book.objects.prefetch_related('author__prof'):\n    b.author.profile\n"
    assert found(models, code) == ["Author.profile"]
    # the relation assigned only after the read
    code = """
    for b in Book.objects.all():
        b.author.name
        b.author = None
    """
    assert found(models, code) == ["Book.author"]


def test_each_step_of_a_chain(models: Models) -> None:
    code = """
    for b in Book.objects.all():
        print(b.author.publisher.authors.count(), b.author.profile)
    """
    result = findings(models, code)
    assert [f.relationship for f in result] == [
        "Book.author",
        "Author.publisher",
        "Publisher.authors",
        "Author.profile",
    ]
    assert result[1].fix == 'Book.objects.select_related("author__publisher")'
    assert (
        result[2].fix == 'Book.objects.prefetch_related("author__publisher__authors")'
    )


def test_a_step_after_a_loaded_one(models: Models) -> None:
    code = """
    for b in Book.objects.select_related("author"):
        print(b.author.name, b.author.publisher.name)
    """
    (finding,) = findings(models, code)
    assert finding.labels == ["Book.author", "Author.publisher"]
    assert finding.fix == 'Book.objects.select_related("author__publisher")'


def test_a_generic_foreign_key_needs_prefetch_related(models: Models) -> None:
    (finding,) = findings(models, "for m in Bookmark.objects.all():\n    m.target\n")
    assert finding.fix == 'Bookmark.objects.prefetch_related("target")'


@pytest.mark.parametrize(
    "code",
    [
        # built in steps, the lookup in none of them
        (
            "def f(q):\n    qs = Book.objects.all()\n    if q:\n"
            "        qs = qs.filter(title=q)\n    qs = qs.order_by('id')\n"
            "    for b in qs:\n        b.author\n"
        ),
        # a lookup that is cleared again
        (
            "for b in Book.objects.select_related('author').select_related(None):\n"
            "    b.author\n"
        ),
        (
            "for b in Book.objects.prefetch_related('author').prefetch_related(None):\n"
            "    b.author\n"
        ),
        # prefetch_related() without lookups adds none
        "for b in Book.objects.prefetch_related():\n    b.author\n",
        # a lookup of another relation, or a longer one through another
        "for b in Book.objects.select_related('author__publisher'):\n    b.tags.all()\n",
        "for b in Book.objects.prefetch_related('tags'):\n    b.reviews.count()\n",
        # select_related() without arguments, replaced
        "for b in Book.objects.select_related().select_related(None):\n    b.author\n",
        "for b in Book.objects.select_related().select_related('tags'):\n    b.author\n",
        # a manager whose queryset loads nothing
        "for s in Shelf.plain.all():\n    s.owner\n",
        "for s in Shelf.objects.all():\n    s.books.all()\n",
        # async iteration
        "async def f():\n    async for b in Book.objects.filter(pages=1):\n        b.author\n",
    ],
)
def test_reported(models: Models, code: str) -> None:
    assert len(found(models, code)) == 1


# --- what is not reported ---


@pytest.mark.parametrize(
    "query",
    [
        "Book.objects.select_related('author')",
        "Book.objects.select_related('author__publisher')",
        "Book.objects.select_related('author', 'tags')",
        "Book.objects.select_related()",  # every non-null foreign key
        "Book.objects.prefetch_related('author')",
        "Book.objects.prefetch_related(Prefetch('author'))",
        "Book.objects.prefetch_related(Prefetch(lookup='author'))",
        "Book.objects.filter(pages=1).select_related('author').order_by('id')",
        # what it cannot read: taken as loading everything
        "Book.objects.select_related(*fields)",
        "Book.objects.select_related(**fields)",
        "Book.objects.select_related(field)",
        "Book.objects.prefetch_related(lookup)",
        "Book.objects.prefetch_related(make_prefetch())",
        "Book.objects.prefetch_related(Prefetch(name))",
        "Book.objects.prefetch_related(Prefetch(*args))",
        "Book.objects.prefetch_related(Prefetch(**kwargs))",
        "Book.objects.fetch_mode(FETCH_PEERS)",  # Django 6.1
        # ... also with more lookups after it
        "Book.objects.select_related().prefetch_related('tags')",
        "Book.objects.fetch_mode(FETCH_PEERS).select_related('publisher')",
        "Book.objects.prefetch_related(lookup).select_related('publisher')",
        # iterator() without chunk_size after prefetch_related() raises
        "Book.objects.prefetch_related('tags').iterator()",
    ],
)
def test_a_lookup_that_loads_it(models: Models, query: str) -> None:
    code = f"for b in {query}:\n    print(b.author.name)\n"
    assert found(models, code) == []


@pytest.mark.parametrize(
    "code",
    [
        # reads that run no query, or one that a lookup would not answer
        "for b in Book.objects.all():\n    b.tags\n",
        "for b in Book.objects.all():\n    b.tags.add(tag)\n",
        "for b in Book.objects.all():\n    b.tags.filter(name='x').count()\n",
        "for b in Book.objects.all():\n    b.tags.all().filter(name='x')\n",
        "for b in Book.objects.all():\n    b.author_id\n",
        "for b in Book.objects.all():\n    b.author = None\n",
        "for b in Book.objects.all():\n    for t in b.tags:\n        t.books.count()\n",
        # loaded with the rows
        "for b in Book.objects.prefetch_related('tags'):\n    b.tags.all()\n",
        "for b in Book.objects.prefetch_related(Prefetch('tags')):\n    b.tags.count()\n",
        (
            "for a in Author.objects.prefetch_related('books__tags'):\n"
            "    for b in a.books.all():\n        b.tags.all()\n"
        ),
        # Prefetch with its own queryset (or to_attr): everything below it
        (
            "for a in Author.objects.prefetch_related(\n"
            "    Prefetch('books', queryset=Book.objects.select_related('author'))\n"
            "):\n    for b in a.books.all():\n        b.author.publisher\n"
        ),
        (
            "for a in Author.objects.prefetch_related(\n"
            "    Prefetch('books', Book.objects.all(), 'book_list')\n"
            "):\n    a.books.count()\n"
        ),
        # by the manager's own queryset
        "for s in Shelf.objects.all():\n    s.owner\n",
        "for s in Shelf.everything.filter(id=1):\n    s.books.all()\n",
        "for s in Shelf.everything.prefetch_related('books'):\n    s.owner\n",
        (
            "for b in Book.objects.prefetch_related('tags').iterator(chunk_size=9):\n"
            "    b.tags.all()\n"
        ),
        # built in steps, the lookup in one of them (also in a branch)
        (
            "def f(q):\n    qs = Book.objects.all()\n    if q:\n"
            "        qs = qs.select_related('author')\n"
            "    for b in qs:\n        b.author\n"
        ),
        # not a queryset of model instances
        "for b in Book.objects:\n    b.author\n",
        "for b in list(Book.objects):\n    b.author\n",
        "for b in Book.objects.values('author'):\n    b.author\n",
        "for b in Book.objects.values_list('id'):\n    b.author\n",
        "for b in Book.objects.published():\n    b.author\n",
        "for s in Shelf.custom.all():\n    s.owner\n",
        "for b in Book.objects.all()[0]:\n    b.author\n",
        "for b in [Book.objects.get(id=1)]:\n    b.author\n",
        "for b in Book.objects.raw('SELECT 1'):\n    b.author\n",
        # a Django model in SQLAlchemy's select()
        "for b in session.scalars(select(Book)):\n    b.author\n",
        "for b in session.query(Book):\n    b.author\n",
        # assigned twice
        "qs = Book.objects.all()\nqs = other()\nfor b in qs:\n    b.author\n",
        "qs = other()\nqs = qs.filter(id=1)\nfor b in qs:\n    b.author\n",
        # prefetch_related_objects() in the function: not followed
        (
            "def f():\n    books = list(Book.objects.all())\n"
            "    prefetch_related_objects(books, 'author')\n"
            "    for b in books:\n        b.author\n"
        ),
        # runs once
        "for b in Book.objects.all():\n    print(b.author)\n    break\n",
        # suppressed
        "for b in Book.objects.all():\n    b.author  # queryguard: ignore\n",
    ],
)
def test_not_reported(models: Models, code: str) -> None:
    assert found(models, code) == []


def test_the_fix_names_the_manager(models: Models) -> None:
    (finding,) = findings(models, "for s in Shelf.plain.all():\n    s.owner\n")
    assert finding.fix == 'Shelf.plain.select_related("owner")'


def test_django_has_no_identity_map(models: Models) -> None:
    # SQLAlchemy answers a many-to-one from the identity map when the
    # function loaded every target first; Django loads it again per row
    code = """
    def f():
        authors = list(Author.objects.all())
        for b in Book.objects.all():
            b.author
    """
    assert found(models, code) == ["Book.author"]


def test_loads_covers() -> None:
    loads = Loads(
        select=frozenset({("author", "publisher")}),
        prefetch=frozenset({("tags",)}),
        deep=frozenset({("reviews",)}),
    )
    assert loads.covers(["author"])
    assert loads.covers(["author", "publisher"])
    assert not loads.covers(["author", "publisher", "authors"])
    assert loads.covers(["tags"])
    assert not loads.covers(["tags", "books"])
    assert loads.covers(["reviews", "book", "author"])
    assert not loads.covers(["profile"])
    assert Loads(everything=True).covers(["anything"])
    assert Loads(select_all=True).covers(["anything"])
