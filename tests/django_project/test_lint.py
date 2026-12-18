"""The static check with Django: ``--django-settings`` and the relations of _meta.

The analysis of the code itself is in tests/test_lint_django.py, without
Django; these read the test project's models and run the command.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from django.db.models import Prefetch

from pytest_queryguard import lint, lint_django
from pytest_queryguard.lint import Loads, Relationship

from .library.models import AuthorProfile, Book, Review

SETTINGS = "tests.django_project.settings"
M = "tests.django_project.library.models"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def models() -> lint.Models:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DJANGO_SETTINGS_MODULE", SETTINGS)
        return lint_django.load_django_models(SETTINGS)


def test_the_relations_of_each_model(models: lint.Models) -> None:
    book = models.classes[f"{M}.Book"]
    assert book.django
    assert book.relationships == {
        "author": Relationship("author", True, True, f"{M}.Author"),
        "tags": Relationship("tags", True, False, f"{M}.Tag", manager=True),
        # the reviews of a book's manager have their book set: the way back
        "reviews": Relationship(
            "reviews", True, False, f"{M}.Review", manager=True, back="book"
        ),
        "bookmarks": Relationship(
            "bookmarks", True, False, f"{M}.Bookmark", manager=True
        ),
    }
    assert {"title", "author", "tags"} <= book.attributes
    author = models.classes[f"{M}.Author"].relationships
    assert author["profile"] == Relationship(
        "profile", True, True, f"{M}.AuthorProfile", query_name="profile", back="author"
    )
    profile = models.classes[f"{M}.AuthorProfile"].relationships
    assert profile["author"].back == "profile"  # a one-to-one sets the other side
    assert author["books"].manager
    # a generic foreign key: prefetch_related() only
    target = models.classes[f"{M}.Bookmark"].relationships["target"]
    assert target == Relationship("target", True, False, "")
    # multi-table inheritance: the child's link to its parent runs no query,
    # the parent's reverse one-to-one to the child does
    assert "place_ptr" not in models.classes[f"{M}.Restaurant"].relationships
    place = models.classes[f"{M}.Place"].relationships
    assert place["restaurant"] == Relationship(
        "restaurant",
        True,
        True,
        f"{M}.Restaurant",
        query_name="restaurant",
        back="place_ptr",
    )
    # the models of the other installed apps are read too
    assert models.unique("User") is not None
    assert book.managers == {"objects": Loads(), "_default_manager": Loads()}
    assert (book.default_loads, book.base_loads) == (Loads(), Loads())


def test_a_reverse_one_to_one_with_a_query_name() -> None:
    rel = AuthorProfile._meta.get_field("author").remote_field
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(rel, "related_query_name", "prof")
        found = lint_django._relationships([rel])
    assert found["profile"].lookup == "prof"


def test_a_relation_to_a_model_django_could_not_resolve() -> None:
    field = SimpleNamespace(
        is_relation=True,
        name="other",
        related_model="nope.Missing",  # a lazy reference never resolved
        many_to_one=True,
        one_to_one=False,
    )
    assert lint_django._relationships([field]) == {}


def test_what_a_queryset_loads() -> None:
    queryset = Book.objects.select_related("author__publisher").prefetch_related(
        "tags",
        Prefetch("reviews", queryset=Review.objects.all()),
        Prefetch("bookmarks", to_attr="marks"),
        Prefetch("author__books"),
    )
    assert lint_django._loads(queryset) == Loads(
        False,
        frozenset({("author",), ("author", "publisher")}),
        frozenset({("tags",), ("author", "books")}),
        frozenset({("reviews",), ("bookmarks",)}),
    )
    # select_related() without arguments (deprecated in Django 6.1)
    every = Book.objects.all()
    every.query.select_related = True
    assert lint_django._loads(every) == Loads(select_all=True)
    if hasattr(Book.objects, "fetch_mode"):  # Django 6.1
        from django.db.models import FETCH_PEERS

        peers = Book.objects.fetch_mode(FETCH_PEERS)
        assert lint_django._loads(peers) == Loads(everything=True)


def test_managers_that_are_not_followed() -> None:
    class Broken:
        name = "broken"

        def get_queryset(self) -> Any:
            raise RuntimeError("a custom manager")

    class Values:
        name = "values"

        def get_queryset(self) -> Any:
            return Book.objects.values("id")

    class Querying:
        name = "querying"

        def get_queryset(self) -> Any:
            Book.objects.count()  # a query: refused, not run
            return Book.objects.all()

    class Odd:
        name = "odd"

        def get_queryset(self) -> Any:
            queryset = Book.objects.all()
            queryset._prefetch_related_lookups = (object(),)
            return queryset

    meta = SimpleNamespace(
        managers=[Broken(), Values(), Querying(), Odd(), Book.objects],
        default_manager=Broken(),
    )
    found = lint_django._managers(SimpleNamespace(_meta=meta))
    assert found == {"odd": Loads(everything=True), "objects": Loads()}


VIEWS = f"""\
from django.db.models import Prefetch

from {M} import Author, Book


def titles():
    rows = []
    for book in Book.objects.filter(pages__gt=1).order_by("id"):
        rows.append((book.title, book.author.name, [t.name for t in book.tags.all()]))
    return rows


def loaded():
    return [
        (b.author.name, b.tags.count())
        for b in Book.objects.select_related("author").prefetch_related("tags")
    ]
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "views.py").write_text(VIEWS, encoding="utf-8")
    (tmp_path / "ok.py").write_text(
        f"from {M} import Book\n\n"
        "for b in Book.objects.select_related('author'):\n    print(b.author)\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", SETTINGS)
    return tmp_path


def test_the_command(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = ["--django-settings", SETTINGS, "--format", "json", "views.py", "ok.py"]
    assert lint.main(args) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["files"] == 2
    assert [
        (f["file"], f["line"], f["relationship"], f["fix"]) for f in data["findings"]
    ] == [
        ("views.py", 9, "Book.author", 'Book.objects.select_related("author")'),
        ("views.py", 9, "Book.tags", 'Book.objects.prefetch_related("tags")'),
    ]
    assert lint.main(["--django-settings", SETTINGS, "ok.py"]) == 0
    out = capsys.readouterr().out
    assert out == "queryguard lint (experimental): 0 findings in 1 file\n"


def test_the_text_and_github_output(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert lint.main(["--django-settings", SETTINGS, "views.py"]) == 1
    out = capsys.readouterr().out
    assert out.startswith(
        textwrap.dedent(
            """\
            views.py:9:39: Book.author is lazy-loaded once per row (N+1)
              in the loop at line 8 over the query at line 8 in titles
              rule: queryguard/static-relationship-load  label: Book.author
              fix: load it with the parent query, e.g.
                   Book.objects.select_related("author")
            """
        )
    )
    args = ["--django-settings", SETTINGS, "--format", "github", "views.py"]
    assert lint.main(args) == 1
    out = capsys.readouterr().out
    assert (
        'Fix: load it with the parent query, e.g. Book.objects.prefetch_related("tags")'
        in out
    )


def test_without_django(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "django", None)
    assert lint.main(["--django-settings", SETTINGS, "views.py"]) == 2
    assert "--django-settings needs Django installed" in capsys.readouterr().err


def test_settings_that_do_not_import(tmp_path: Path) -> None:
    # in a process of its own: this one has Django set up already
    (tmp_path / "views.py").write_text("x = 1\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    env.pop("DJANGO_SETTINGS_MODULE", None)
    command = [sys.executable, "-m", "pytest_queryguard.lint"]
    result = subprocess.run(
        [*command, "--django-settings", "no_such_settings", "views.py"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "cannot set Django up with no_such_settings" in result.stderr
