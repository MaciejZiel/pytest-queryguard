"""The plugin end to end in a pytest-django session: report, strict mode, files.

Each test runs pytest in a subprocess on a test module of its own, with the
test project's settings, as a Django project runs its suite.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.conftest import INNER_ADDOPTS

ROOT = Path(__file__).resolve().parents[2]

SESSION = """
import pytest
from tests.django_project.library.models import Author, Book, Publisher
from tests.django_project.library.seed import seed


@pytest.fixture
def seeded(db):
    seed()


def test_n_plus_one(seeded):
    names = [book.author.name for book in Book.objects.all()]
    assert len(names) == 18


def test_clean(seeded):
    names = [book.author.name for book in Book.objects.select_related("author")]
    assert len(names) == 18


def test_writes(seeded):
    for i in range(3):
        Publisher.objects.create(name=f"p{i}")
"""


@pytest.fixture
def project(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> pytest.Pytester:
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "tests.django_project.settings")
    monkeypatch.setenv("QUERYGUARD_DJANGO_TEST_NAME", "test_qg_inner")
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")])
    )
    pytester.makepyfile(test_books=SESSION)
    return pytester


def _run(project: pytest.Pytester, *args: str) -> pytest.RunResult:
    return project.runpytest_subprocess(
        "-p", "no:cacheprovider", "-p", "no:randomly", *args
    )


def test_the_report_names_the_django_fix(project: pytest.Pytester) -> None:
    result = _run(project)
    result.assert_outcomes(passed=2, failed=1)
    out = result.stdout.str()
    assert "test_n_plus_one" in out
    assert "Book.author was lazy-loaded 18 times" in out
    assert 'Book.objects.select_related("author")' in out
    assert "parents loaded at test_books.py:12 in test_n_plus_one" in out


SAME_ROWS = """
from tests.django_project.library.models import Book
from tests.django_project.library.seed import seed


def test_rows(db):
    seed()
    rows = []
    for book in Book.objects.all():
        rows.append((book.author.publisher.name, [t.name for t in book.tags.all()]))
    assert len(rows) == 18
"""


def test_loads_for_the_same_rows_are_put_together(project: pytest.Pytester) -> None:
    # pretix: one loop over an order list showed as four findings of count 2;
    # put together, they tell a reviewer it matters
    project.makepyfile(test_rows=SAME_ROWS)
    result = _run(project, "test_rows.py")
    result.assert_outcomes(failed=1)
    out = result.stdout.str()
    assert "3 relationship loads below have their parents from one query," in out
    assert "  at test_rows.py:8: Book.author, Author.publisher, Book.tags" in out
    assert "  together 54 queries; one change to that query can load them all" in out


def test_write_loops_when_switched_on(project: pytest.Pytester) -> None:
    result = _run(project, "-o", "queryguard_write_loop_threshold=2", "-k", "writes")
    result.assert_outcomes(failed=1, deselected=2)
    assert "bulk_create(rows)" in result.stdout.str()


def test_strict_mode_raises_at_the_access(project: pytest.Pytester) -> None:
    result = _run(project, "--queryguard-strict", "-k", "n_plus_one")
    result.assert_outcomes(failed=1, deselected=2)
    out = result.stdout.str()
    assert "queryguard strict: Book.author was lazy-loaded for 2 parents" in out
    assert "test_books.py:12: NPlusOneDetected" in out
    assert "During handling of the above exception" not in out


def test_baseline_json_and_sarif(project: pytest.Pytester) -> None:
    baseline = project.path / "baseline.json"
    _run(project, f"--queryguard-baseline={baseline}", "--queryguard-update-baseline")
    entries = json.loads(baseline.read_text())
    assert "relationship-load" in json.dumps(entries)
    result = _run(
        project,
        f"--queryguard-baseline={baseline}",
        "--queryguard-json=out.json",
        "--queryguard-sarif=out.sarif",
    )
    result.assert_outcomes(passed=3)
    counts = json.loads((project.path / "out.json").read_text())
    assert counts["complete"] is True
    test = counts["tests"]["test_books.py::test_n_plus_one"]
    assert test["statements"] == 19
    assert test["by_verb"] == {"select": 19}
    sarif = json.loads((project.path / "out.sarif").read_text())
    assert sarif["runs"][0]["tool"]["driver"]["name"] == "pytest-queryguard"


def test_budgets_are_written_and_enforced(project: pytest.Pytester) -> None:
    budgets = project.path / "budgets.json"
    _run(
        project,
        "-k",
        "clean",
        f"--queryguard-budgets={budgets}",
        "--queryguard-update-budgets",
    )
    written = json.loads(budgets.read_text())
    assert "1" in json.dumps(written)
    project.makepyfile(
        test_books=SESSION.replace(
            'Book.objects.select_related("author")]',
            'Book.objects.select_related("author")]\n    Author.objects.count()',
        )
    )
    result = _run(project, "-k", "clean", f"--queryguard-budgets={budgets}")
    result.assert_outcomes(failed=1, deselected=2)
    assert "budget" in result.stdout.str()


def test_django_is_not_imported_for_sqlalchemy_alone(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DJANGO_SETTINGS_MODULE", raising=False)
    pytester.makepyfile(
        test_sa="""
import sys
from sqlalchemy import create_engine, text
from pytest_queryguard import record_queries


def test_sqlalchemy_only():
    engine = create_engine("sqlite://")
    with record_queries() as log, engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    assert log.count == 1
    assert "django" not in sys.modules
"""
    )
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-p", "no:django")
    result.assert_outcomes(passed=1)


def test_the_index_check(project: pytest.Pytester) -> None:
    project.makepyfile(
        test_titles="""
from tests.django_project.library.models import Book
from tests.django_project.library.seed import seed


def test_by_title(db):
    seed()
    assert Book.objects.filter(title="book 1.1").count() == 1
"""
    )
    result = _run(project, "--queryguard-index-check", "test_titles.py")
    result.assert_outcomes(failed=1)
    out = result.stdout.str()
    assert "missing-index" in out
    assert "library_book" in out


TEST_CASES = """
from django.test import TestCase, TransactionTestCase

from tests.django_project.library.models import Author, Publisher


class FlushedAfterEachTest(TransactionTestCase):
    # its tear-down flushes the database and emits post_migrate, which runs
    # the same content type and permission queries for every app
    def test_one_query(self):
        Publisher.objects.create(name="p")
        assert Publisher.objects.count() == 1


class InATransaction(TestCase):
    def test_n_plus_one_in_the_test_is_still_found(self):
        publisher = Publisher.objects.create(name="p")
        for i in range(3):
            Author.objects.create(name=f"a{i}", publisher=publisher)
        names = [a.publisher.name for a in Author.objects.all()]
        assert len(names) == 3


class LoopInSetUp(TestCase):
    # setUp() is set-up, as a fixture: not measured
    def setUp(self):
        publisher = Publisher.objects.create(name="p")
        for i in range(3):
            Author.objects.create(name=f"a{i}", publisher=publisher)
        self.names = [a.publisher.name for a in Author.objects.all()]

    def test_one_query(self):
        assert Publisher.objects.count() == 1
"""


def test_django_test_case_set_up_and_tear_down_are_not_measured(
    project: pytest.Pytester,
) -> None:
    project.makepyfile(test_cases=TEST_CASES)
    result = _run(project, "test_cases.py", "--queryguard-json=out.json")
    result.assert_outcomes(passed=2, failed=1)
    tests = json.loads((project.path / "out.json").read_text())["tests"]
    set_up = next(v for k, v in tests.items() if "LoopInSetUp" in k)
    assert set_up["findings"] == []
    assert set_up["statements"] == 1, set_up
    flushed = next(v for k, v in tests.items() if "FlushedAfterEachTest" in k)
    assert flushed["findings"] == []
    # the test's own two statements; not the flush, not post_migrate
    assert flushed["statements"] == 2, flushed
    found = next(v for k, v in tests.items() if "InATransaction" in k)
    assert [f["label"] for f in found["findings"]] == ["Author.publisher"]


TEST_CODE = """
from tests.django_project.library.models import Book
from tests.django_project.library.seed import seed


def test_loop_in_the_test(db):
    seed()
    names = [book.author.name for book in Book.objects.all()]
    assert len(names) == 18


def test_loop_in_the_view(client, db):
    seed()
    assert client.get("/books/").status_code == 200
"""


def test_the_test_codes_n_plus_ones_are_left_out_by_default(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the default, queryguard_test_code = off (conftest sets fail)
    monkeypatch.setenv("PYTEST_ADDOPTS", INNER_ADDOPTS)
    project.makepyfile(test_code=TEST_CODE)
    result = _run(project, "test_code.py", "--queryguard-json=out.json")
    result.assert_outcomes(passed=1, failed=1)
    tests = json.loads((project.path / "out.json").read_text())["tests"]
    in_test = next(v for k, v in tests.items() if "in_the_test" in k)
    assert in_test["findings"] == []
    in_view = next(v for k, v in tests.items() if "in_the_view" in k)
    assert [f["label"] for f in in_view["findings"]] == ["Book.author"]


def test_the_test_codes_n_plus_ones_fail_with_fail(project: pytest.Pytester) -> None:
    project.makepyfile(test_code=TEST_CODE)
    result = _run(project, "test_code.py")
    result.assert_outcomes(failed=2)


DECLARATIVE = """
from rest_framework.test import APIRequestFactory

from tests.django_project.library.models import Author, Book
from tests.django_project.library.seed import seed
from tests.django_project.library.views import AuthorList, AuthorSerializer


def test_nested_serializer_of_a_generic_view(client, db):
    seed()
    assert client.get("/api/authors/").status_code == 200


def test_nested_serializer_of_a_viewset(client, db):
    seed()
    assert client.get("/api/author-set/").status_code == 200


def test_template_response_of_a_function_view(client, db):
    seed()
    assert client.get("/books/later/").status_code == 200


def test_no_middleware_of_the_project(settings, client, db):
    settings.MIDDLEWARE = [m for m in settings.MIDDLEWARE if "PassThrough" not in m]
    seed()
    assert client.get("/api/authors/").status_code == 200


def test_two_requests_from_two_lines(client, db):
    seed()
    assert client.get("/api/authors/").status_code == 200
    Author.objects.create(name="one more")
    assert client.get("/api/authors/").status_code == 200


def test_template_of_a_generic_view(client, db):
    seed()
    assert client.get("/books/list/").status_code == 200


def test_generic_view_called_directly(db):
    seed()
    response = AuthorList.as_view()(APIRequestFactory().get("/api/authors/"))
    assert len(response.data) == 6


def test_loop_in_the_test(db):
    seed()
    names = [book.author.name for book in Book.objects.all()]
    assert len(names) == 18


def test_serializer_used_by_the_test(db):
    seed()
    expected = AuthorSerializer(Author.objects.all(), many=True).data
    assert len(expected) == 6
"""


def test_n_plus_ones_of_views_with_no_line_of_the_project_are_reported(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A generic view, its nested serializer and its template are the
    # application's code although no line of the project is on the stack:
    # the loop runs in Django or DRF. The default queryguard_test_code = off
    # still leaves out the loop of the test itself, and a serializer the test
    # uses itself to build the expected data.
    monkeypatch.setenv("PYTEST_ADDOPTS", INNER_ADDOPTS)
    project.makepyfile(test_declarative=DECLARATIVE)
    result = _run(project, "test_declarative.py", "--queryguard-json=out.json")
    result.assert_outcomes(passed=2, failed=7)
    tests = json.loads((project.path / "out.json").read_text())["tests"]
    labels = {
        key.split("::")[-1]: [f["label"] for f in value["findings"]]
        for key, value in tests.items()
    }
    assert labels == {
        "test_nested_serializer_of_a_generic_view": ["Author.books"],
        "test_nested_serializer_of_a_viewset": ["Author.books"],
        "test_template_response_of_a_function_view": ["Book.author"],
        "test_no_middleware_of_the_project": ["Author.books"],
        "test_two_requests_from_two_lines": ["Author.books"],
        "test_template_of_a_generic_view": ["Book.author"],
        "test_generic_view_called_directly": ["Author.books"],
        "test_loop_in_the_test": [],
        "test_serializer_used_by_the_test": [],
    }
    # No line of the project runs between the view and the statements: the
    # location is the view, not the project's middleware on the stack, with
    # the test's line as its caller; for a view of Django's (ListView), the
    # test's line
    locations = {
        key.split("::")[-1]: [
            (Path(f["file"]).name, f["function"], [s["function"] for s in f["stack"]])
            for f in value["findings"]
        ]
        for key, value in tests.items()
        if value["findings"] and "two_lines" not in key
    }
    assert locations == {
        "test_nested_serializer_of_a_generic_view": [
            ("views.py", "AuthorList", ["test_nested_serializer_of_a_generic_view"])
        ],
        "test_nested_serializer_of_a_viewset": [
            ("views.py", "AuthorViewSet", ["test_nested_serializer_of_a_viewset"])
        ],
        "test_template_response_of_a_function_view": [
            (
                "views.py",
                "book_list_later",
                ["test_template_response_of_a_function_view"],
            )
        ],
        "test_no_middleware_of_the_project": [
            ("views.py", "AuthorList", ["test_no_middleware_of_the_project"])
        ],
        "test_template_of_a_generic_view": [
            ("test_declarative.py", "test_template_of_a_generic_view", [])
        ],
        "test_generic_view_called_directly": [
            ("test_declarative.py", "test_generic_view_called_directly", [])
        ],
    }
    # the second request, with one author more, is the finding: its line
    (two,) = next(v for k, v in tests.items() if "two_lines" in k)["findings"]
    lines = DECLARATIVE.lstrip("\n").splitlines()
    second = max(
        i for i, t in enumerate(lines, 1) if 'client.get("/api/authors/")' in t
    )
    assert (two["function"], [s["line"] for s in two["stack"]]) == (
        "AuthorList",
        [second],
    )


TEST_LOOPS = """
import pytest

from tests.django_project.library.seed import seed
from tests.django_project.library.services import (
    add_publisher,
    tag_counts,
    title_and_author,
)


def test_one_call_per_case(db):
    seed()
    for pk in range(1, 7):
        assert title_and_author(pk)


def test_arrange_with_a_service_in_a_loop(db):
    # as a Django project's tests: a service ten times to reach a limit
    for i in range(10):
        add_publisher(f"p{i}")
    with pytest.raises(ValueError):
        add_publisher("one too many")


def test_a_loop_of_the_application_in_each_pass(db):
    seed()
    for author_id in range(1, 4):
        assert len(tag_counts(author_id)) == 3
"""


def test_a_loop_of_the_test_that_calls_the_application_once_per_pass(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each pass of the first test's loop calls the application, which gets one
    # book and reads its author once: the repetition is the test code's, left
    # out by default. In the second, the application loops over the books of
    # each call: its own N+1, whatever the test's loop does.
    monkeypatch.setenv("PYTEST_ADDOPTS", INNER_ADDOPTS)
    project.makepyfile(test_loops=TEST_LOOPS)
    result = _run(project, "test_loops.py", "--queryguard-json=out.json")
    result.assert_outcomes(passed=2, failed=1)
    tests = json.loads((project.path / "out.json").read_text())["tests"]
    labels = {
        key.split("::")[-1]: [f["label"] for f in value["findings"]]
        for key, value in tests.items()
    }
    assert labels == {
        "test_one_call_per_case": [],
        "test_arrange_with_a_service_in_a_loop": [],
        "test_a_loop_of_the_application_in_each_pass": ["Book.tags"],
    }
    result.stdout.fnmatch_lines(["*N+1 findings in test code left out (2 tests)*"])
    # as warnings with "warn", and as before 1.1.0 with "fail"
    warned = _run(project, "test_loops.py", "-o", "queryguard_test_code=warn")
    warned.assert_outcomes(passed=2, failed=1)
    warned.stdout.fnmatch_lines(
        ["*QueryGuardWarning*", "*Book.author was lazy-loaded 6 times*"]
    )
    _run(project, "test_loops.py", "-o", "queryguard_test_code=fail").assert_outcomes(
        failed=3
    )


TEST_LOOPS_OVER_LINES = """
import os
import sys

from tests.django_project.library.models import Book, Tag
from tests.django_project.library.seed import seed
from tests.django_project.library.services import place_order, shelf_changes


def test_two_lookups_per_call(db):
    seed()
    for pk in range(1, 7):
        assert place_order(pk)


def test_two_relationship_loads_per_call(db):
    seed()
    for author_id in range(2, 7):
        shelf_changes(author_id)


def test_a_receiver_of_an_installed_library(db):
    seed()
    sys.path.insert(0, os.path.abspath("venv/lib/site-packages"))
    import fakeaudit

    tag = Tag.objects.create(name="new")
    try:
        for book in Book.objects.all()[:6]:
            book.tags.add(tag)
    finally:
        fakeaudit.disconnect()
"""

FAKE_AUDIT = """
from django.db.models.signals import m2m_changed

from tests.django_project.library.models import Tag


def log_m2m_changes(sender, instance, action, pk_set, **kwargs):
    if action == "post_add":
        list(Tag.objects.filter(pk__in=pk_set))


m2m_changed.connect(log_m2m_changes, dispatch_uid="fakeaudit")


def disconnect():
    m2m_changed.disconnect(dispatch_uid="fakeaudit")
"""


def test_a_loop_of_the_test_over_calls_that_query_on_separate_lines(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pretalx: each release that a loop of the test makes reads the talks of
    # two schedules on lines of their own; paperless-ngx: a loop of the test
    # adds a tag to each document, and the audit log's receiver (an
    # installed library, not the project) runs a query per call. The
    # repetition is the test code's: left out by default.
    monkeypatch.setenv("PYTEST_ADDOPTS", INNER_ADDOPTS)
    audit = project.path / "venv" / "lib" / "site-packages" / "fakeaudit"
    audit.mkdir(parents=True)
    (audit / "__init__.py").write_text(FAKE_AUDIT)
    project.makepyfile(test_lines=TEST_LOOPS_OVER_LINES)
    result = _run(project, "test_lines.py", "--queryguard-json=out.json")
    result.assert_outcomes(passed=3)
    tests = json.loads((project.path / "out.json").read_text())["tests"]
    assert all(value["findings"] == [] for value in tests.values())
    result.stdout.fnmatch_lines(["*N+1 findings in test code left out (3 tests)*"])
    failed = _run(project, "test_lines.py", "-o", "queryguard_test_code=fail")
    failed.assert_outcomes(failed=3)
    failed.stdout.fnmatch_lines(["*Author.books was lazy-loaded*"])


THREADS = """
import threading

import pytest
from django.db import connection

from tests.django_project.library.seed import seed
from tests.django_project.library.services import place_order, titles_in_threads


def run_concurrently(fn, threads=5):
    # as django-oscar's oscar.test.utils.run_concurrently
    def worker():
        try:
            fn()
        finally:
            connection.close()

    started = [threading.Thread(target=worker) for _ in range(threads)]
    for thread in started:
        thread.start()
    for thread in started:
        thread.join()


@pytest.mark.django_db(transaction=True)
def test_threads_of_the_test():
    seed()
    run_concurrently(lambda: place_order(1))


@pytest.mark.django_db(transaction=True)
def test_threads_of_the_application():
    seed()
    assert len(titles_in_threads([1, 2, 3, 4, 5, 6])) == 6


def test_requests_to_the_live_server(live_server, transactional_db):
    # each request runs in a thread of the server: three gets per request
    from urllib.request import urlopen

    from pytest_queryguard import record_queries

    seed()
    with record_queries() as log:
        for _ in range(3):
            with urlopen(live_server.url + "/books/three/") as response:
                assert response.status == 200
    # the server's statements are seen: nine gets, three per request
    assert len([q for q in log if "library_book" in q.sql]) >= 9
"""


def test_threads_that_the_test_starts_count_each_on_its_own(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # django-oscar's concurrency test: five threads of the test, each placing
    # an order on its connection, are five units of work, as five requests
    # are. A fan-out of the application, a thread per item, is still a loop.
    # The requests of the live server, each in a thread of its own, count
    # one by one as the test client's do.
    monkeypatch.setenv("PYTEST_ADDOPTS", INNER_ADDOPTS)
    project.makepyfile(test_threads=THREADS)
    result = _run(project, "test_threads.py", "--queryguard-json=out.json")
    tests = json.loads((project.path / "out.json").read_text())["tests"]
    kinds = {
        key.split("::")[-1]: [f["kind"] for f in value["findings"]]
        for key, value in tests.items()
    }
    assert kinds == {
        "test_threads_of_the_test": [],
        "test_threads_of_the_application": ["repeated-statement"],
        "test_requests_to_the_live_server": [],
    }
    result.assert_outcomes(passed=2, failed=1)


def test_the_setup_of_a_fixture_is_checked(project: pytest.Pytester) -> None:
    """queryguard_fixtures: the view a fixture calls, not the rows it seeds."""
    project.makepyfile(
        shop="""
        from tests.django_project.library.models import Book


        def author_names():
            return [book.author.name for book in Book.objects.all()]
        """,
        test_books="""
        import pytest
        from tests.django_project.library.seed import seed
        from shop import author_names


        @pytest.fixture
        def seeded(db):
            seed()


        @pytest.fixture
        def names(seeded):
            return author_names()


        def test_names(names):
            assert len(names) == 18


        def test_seeded(seeded):
            pass
        """,
    )
    _run(project).assert_outcomes(passed=2)
    result = _run(project, "-o", "queryguard_fixtures=fail")
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(
        [
            "*N+1 detected in the setup of fixture 'names'",
            "*Book.author was lazy-loaded 18 times*",
        ]
    )


def test_the_set_up_of_a_django_test_case_is_checked(project: pytest.Pytester) -> None:
    """queryguard_fixtures: setUpTestData() at the class's first test, setUp()
    at each; not the rows they seed."""
    project.makepyfile(
        shop="""
        from tests.django_project.library.models import Book


        def author_names():
            return [book.author.name for book in Book.objects.all()]
        """,
        test_books="""
        from django.test import TestCase
        from tests.django_project.library.seed import seed
        from shop import author_names


        class TestData(TestCase):
            @classmethod
            def setUpTestData(cls):
                seed()
                cls.names = author_names()

            def test_a(self):
                pass

            def test_b(self):
                pass


        class TestSetUp(TestCase):
            def setUp(self):
                seed()
                self.names = author_names()

            def test_a(self):
                assert len(self.names) == 18


        class TestSeedsOnly(TestCase):
            @classmethod
            def setUpTestData(cls):
                seed()

            def test_a(self):
                pass
        """,
    )
    _run(project).assert_outcomes(passed=4)
    result = _run(project, "-o", "queryguard_fixtures=fail")
    result.assert_outcomes(passed=2, failed=2)
    result.stdout.fnmatch_lines(
        ["*N+1 detected in setUpClass()", "*N+1 detected in setUp()"]
    )


def test_the_fixture_files_of_a_django_test_case_are_not_checked(
    project: pytest.Pytester,
) -> None:
    """Django's own setUpClass() loads them: no line of the project's to fix."""
    rows: list[dict[str, object]] = [
        {"model": "library.author", "pk": 1, "fields": {"name": "a"}},
        *(
            {"model": "library.tag", "pk": pk, "fields": {"name": f"t{pk}"}}
            for pk in range(1, 4)
        ),
        *(
            {
                "model": "library.book",
                "pk": pk,
                "fields": {"title": f"b{pk}", "author": 1, "tags": [1, 2, 3]},
            }
            for pk in range(1, 13)
        ),
    ]
    data = project.path / "books.json"
    data.write_text(json.dumps(rows))
    project.makepyfile(
        shop="""
        from tests.django_project.library.models import Book


        def author_names():
            return [book.author.name for book in Book.objects.all()]
        """,
        test_books=f"""
        from django.test import TestCase
        from tests.django_project.library.models import Book
        from shop import author_names


        class TestFiles(TestCase):
            fixtures = [{str(data)!r}]

            def test_a(self):
                assert Book.objects.count() == 12


        class TestFilesAndData(TestFiles):
            @classmethod
            def setUpTestData(cls):
                cls.count = Book.objects.count()


        class TestFilesAndLoop(TestFiles):
            @classmethod
            def setUpTestData(cls):
                cls.names = author_names()
        """,
    )
    result = _run(
        project,
        "-o",
        "queryguard_fixtures=fail",
        "-o",
        "queryguard_write_loop_threshold=5",
    )
    result.assert_outcomes(passed=2, failed=1)
    result.stdout.fnmatch_lines(["*N+1 detected in setUpClass()"])
    result.stdout.no_fnmatch_line("*library_book_tags*")


ASYNC_LINES = """
import pytest
from asgiref.sync import async_to_sync
from tests.django_project.library.seed import seed
from asynclib import count_by, count_each


@pytest.fixture
def seeded(db):
    seed()


def test_lines(seeded):
    async def go():
        await count_by("a")
        await count_by("b")
        await count_by("c")
        await count_by("d")
        await count_by("e")

    async_to_sync(go)()


def test_loop(seeded):
    async_to_sync(count_each)("abcde")
"""

ASYNC_LIB = """
from tests.django_project.library.models import Author


async def count_by(name):
    return await Author.objects.filter(name=name).acount()


async def count_each(names):
    return [await count_by(name) for name in names]
"""


def test_async_calls_on_separate_lines_are_no_loop(project: pytest.Pytester) -> None:
    # the query runs in asgiref's thread, whose stack has no line of the test
    project.makepyfile(asynclib=ASYNC_LIB, test_books=ASYNC_LINES)
    result = _run(project, "--queryguard-mode=fail")
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(
        ["*the same statement ran 5 times*", "FAILED*test_loop*"]
    )


ASYNC_APP = """
from asgiref.sync import sync_to_async
from tests.django_project.library.models import Author


async def one(pk):
    return await Author.objects.filter(pk=pk).acount()


async def each(pks):
    return [await one(pk) for pk in pks]
"""

ASYNC_FROM_SYNC = """
import asynclib
from asgiref.sync import async_to_sync, sync_to_async
from tests.django_project.library.models import Author


def test_loop_in_the_test(db):
    for pk in range(6):
        async_to_sync(asynclib.one)(pk)


def test_lines(db):
    one = async_to_sync(asynclib.one)
    one(1)
    one(2)
    one(3)
    one(4)
    one(5)
    one(6)


def test_other_callables_in_the_test(db):
    async def go():
        for pk in range(6):
            await sync_to_async(list)(Author.objects.filter(pk=pk))

    async_to_sync(go)()


def test_loop_in_the_application(db):
    async_to_sync(asynclib.each)(range(6))


def test_loop_in_the_application_twice(db):
    for _ in range(2):
        async_to_sync(asynclib.each)(range(6))
"""


def test_async_code_called_from_a_sync_test(project: pytest.Pytester) -> None:
    # asgiref runs the event loop in a thread of its own while the test waits
    # in this one, where the queries run: the call path is in two parts
    project.makepyfile(asynclib=ASYNC_APP, test_books=ASYNC_FROM_SYNC)
    result = _run(project, "--queryguard-mode=fail", "-o", "queryguard_test_code=off")
    result.assert_outcomes(passed=3, failed=2)
    result.stdout.fnmatch_lines_random(
        [
            "FAILED*test_loop_in_the_application -*",
            "FAILED*test_loop_in_the_application_twice -*",
        ]
    )


NEAR = """
import pytest
from tests.django_project.library.models import Author
from tests.django_project.library.seed import seed

import near_views


@pytest.fixture
def seeded(db):
    seed()


def test_three(seeded):
    ids = list(Author.objects.values_list("pk", flat=True)[:3])
    assert len(near_views.names(ids)) == 3
"""

NEAR_VIEWS = """
from tests.django_project.library.models import Author


def names(ids):
    return [Author.objects.get(pk=i).name for i in ids]
"""


def test_the_report_names_a_loop_below_the_limit(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTEST_ADDOPTS", INNER_ADDOPTS)
    monkeypatch.syspath_prepend(project.path)
    project.makepyfile(test_near=NEAR, near_views=NEAR_VIEWS)
    result = _run(project, "test_near.py", "--queryguard-report")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(
        [
            "possible loops with too few runs to be reported *",
            "  3 runs at near_views.py:5 in names, below the limit of 5  *::test_three)",
        ]
    )
