"""``pytest_queryguard.django``: N+1 detection under ``manage.py test``.

Each test runs ``python -m django test`` in a subprocess on a project of its
own in ``tmp_path``: settings that extend the test project's, an application
module (``shop``) with the loops, and a package of unittest test cases. The
subprocess uses SQLite whatever ``QUERYGUARD_DJANGO_DB`` says: the runner is
the same on every database, and a server's test database is held by the outer
session.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured

from pytest_queryguard import baseline as baselines
from pytest_queryguard import compare, plugin, trend
from pytest_queryguard import django as qg_django

ROOT = Path(__file__).resolve().parents[2]

SHOP = """
from tests.django_project.library.models import Author, Book


def book_lines():
    return [f"{book.title} by {book.author.name}" for book in Book.objects.all()]


def book_lines_fixed():
    return [
        f"{book.title} by {book.author.name}"
        for book in Book.objects.select_related("author")
    ]


def authors_one_by_one(ids):
    return [Author.objects.get(pk=pk).name for pk in ids]


def one_author(pk):
    return Author.objects.get(pk=pk).name
"""

CASES = """
import unittest

from django.test import TestCase

from pytest_queryguard import ignore
from shop import authors_one_by_one, book_lines, book_lines_fixed
from tests.django_project.library.models import Book
from tests.django_project.library.seed import seed


class Books(TestCase):
    @classmethod
    def setUpTestData(cls):
        seed()
        book_lines()  # an N+1 outside the test: not measured

    def test_n_plus_one(self):
        self.assertEqual(len(book_lines()), 18)

    def test_clean(self):
        self.assertEqual(len(book_lines_fixed()), 18)

    def test_repeated(self):
        self.assertEqual(len(authors_one_by_one(range(1, 7))), 6)

    def test_in_block(self):
        with ignore("relationship-load"):
            self.assertEqual(len(book_lines()), 18)

    def test_loop_in_the_test(self):
        names = [book.author.name for book in Book.objects.all()]
        self.assertEqual(len(names), 18)

    def test_fails_on_its_own(self):
        book_lines()
        self.assertEqual(1, 2)

    @unittest.skip("skipped")
    def test_skipped(self):
        book_lines()
"""


def _project(tmp_path: Path, cases: str, queryguard: dict[str, Any] | None) -> Path:
    (tmp_path / "shop.py").write_text(SHOP)
    settings = [
        "from tests.django_project.settings import *  # noqa: F403",
        (
            'DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", '
            '"NAME": ":memory:"}}'
        ),
        'TEST_RUNNER = "pytest_queryguard.django.QueryGuardRunner"',
    ]
    if queryguard is not None:
        settings.append(f"QUERYGUARD = {queryguard!r}")
    (tmp_path / "qg_settings.py").write_text("\n".join(settings) + "\n")
    package = tmp_path / "cases"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "test_books.py").write_text(textwrap.dedent(cases))
    return tmp_path


def _run(
    project: Path, *args: str, command: tuple[str, ...] = ("-m", "django")
) -> subprocess.CompletedProcess[str]:
    """``python -m django test -v 2 *args`` in the project."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("QUERYGUARD_")}
    env["DJANGO_SETTINGS_MODULE"] = "qg_settings"
    env["PYTHONPATH"] = os.pathsep.join([str(project), str(ROOT)])
    # The tests rewrite qg_settings.py between runs, sometimes to a file of the
    # same size within the same second ('fail' -> 'warn'); a cached .pyc,
    # checked by mtime in seconds and size, would then be loaded stale.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTHONWARNINGS", None)
    return subprocess.run(
        [sys.executable, *command, "test", "-v", "2", *args],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _pytest(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """``python -m pytest *args`` in the project, with pytest-django."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("QUERYGUARD_")}
    env.pop("PYTEST_ADDOPTS", None)
    env["DJANGO_SETTINGS_MODULE"] = "qg_settings"
    env["PYTHONPATH"] = os.pathsep.join([str(project), str(ROOT)])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:randomly",
            *args,
        ],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _outcomes(output: str) -> dict[str, str]:
    """test name -> ok, FAIL, ERROR or skipped, from the -v 2 lines."""
    found: dict[str, str] = {}
    for line in output.splitlines():
        if line.startswith("test_") and " ... " in line:
            name = line.split(" ", 1)[0]
            found[name] = line.rsplit(" ... ", 1)[1].split(" ", 1)[0]
    return found


def _failure(output: str, name: str) -> str:
    """The report of one failing test."""
    start = output.index(f"FAIL: {name} ")
    end = output.find("\n=====", start)
    return output[start : end if end != -1 else None]


def test_fail_mode_fails_the_n_plus_ones_of_the_application(tmp_path: Path) -> None:
    result = _run(_project(tmp_path, CASES, None))
    output = result.stderr
    assert result.returncode == 1, output
    assert _outcomes(output) == {
        "test_clean": "ok",
        "test_fails_on_its_own": "FAIL",
        "test_in_block": "ok",
        "test_loop_in_the_test": "ok",
        "test_n_plus_one": "FAIL",
        "test_repeated": "FAIL",
        "test_skipped": "skipped",
    }, output
    report = _failure(output, "test_n_plus_one")
    assert "AssertionError: queryguard: N+1 detected" in report
    assert "Book.author was lazy-loaded 18 times" in report
    assert "first at shop.py:6 in book_lines" in report
    assert 'Book.objects.select_related("author")' in report
    # the report is the message alone: no frame of the plugin
    assert "pytest_queryguard" not in report
    repeated = _failure(output, "test_repeated")
    assert "kind: repeated-statement" in repeated
    assert "in_bulk" in repeated
    # a test that fails on its own is reported for its own failure
    own = _failure(output, "test_fails_on_its_own")
    assert "1 != 2" in own
    assert "queryguard" not in own


MANAGE_PY = """
import sys


def main():
    from django.core.management import execute_from_command_line

    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
"""


def test_manage_py_is_not_the_application(tmp_path: Path) -> None:
    # under manage.py test no pluggy frame ends the walk outwards from a
    # test: it ends at unittest's, so manage.py's main() is not the code the
    # test's loop calls into, and is not in the "called from" lines
    project = _project(tmp_path, CASES, None)
    (project / "manage.py").write_text(MANAGE_PY, encoding="utf-8")
    result = _run(project, command=("manage.py",))
    output = result.stderr
    assert _outcomes(output)["test_loop_in_the_test"] == "ok", output
    assert "manage.py" not in _failure(output, "test_n_plus_one")


OWN_OUTCOMES = """
import unittest

from django.test import TestCase

from pytest_queryguard.django import QueryGuardTestCase
from shop import book_lines
from tests.django_project.library.seed import seed


class Books({bases}):
    @classmethod
    def setUpTestData(cls):
        seed()

    def test_fails(self):
        book_lines()
        self.assertEqual(1, 2)

    def test_errors(self):
        book_lines()
        raise RuntimeError("boom")

    def test_skips(self):
        book_lines()
        self.skipTest("not today")

    def test_a_subtest_fails(self):
        book_lines()
        with self.subTest(i=1):
            self.assertEqual(1, 2)

    @unittest.expectedFailure
    def test_expected_failure(self):
        book_lines()
        self.assertEqual(1, 2)

    def test_n_plus_one(self):
        book_lines()


class SetUpFails({bases}):
    @classmethod
    def setUpTestData(cls):
        seed()

    def setUp(self):
        book_lines()
        raise RuntimeError("setUp boom")

    def test_after_set_up(self):
        pass


class CleanupFails({bases}):
    @classmethod
    def setUpTestData(cls):
        seed()

    def test_with_a_failing_cleanup(self):
        self.addCleanup(self.fail, "cleanup failed")
        book_lines()
"""


def _with_django_s_runner(project: Path) -> None:
    settings = project / "qg_settings.py"
    settings.write_text(
        settings.read_text().replace(
            "pytest_queryguard.django.QueryGuardRunner",
            "django.test.runner.DiscoverRunner",
        )
    )


@pytest.mark.parametrize("runner", ["QueryGuardRunner", "mixin"])
def test_a_test_that_fails_or_skips_on_its_own_gets_no_n_plus_one_report(
    tmp_path: Path, runner: str
) -> None:
    # unittest sets the outcome back to success for each cleanup, so the
    # analysis, which runs as one, must not read it: each test here is
    # reported once, for its own outcome, and only test_n_plus_one for the N+1
    mixin = runner == "mixin"
    bases = "QueryGuardTestCase, TestCase" if mixin else "TestCase"
    project = _project(tmp_path, OWN_OUTCOMES.format(bases=bases), None)
    if mixin:
        _with_django_s_runner(project)
    output = _run(project).stderr
    assert output.count("queryguard: N+1 detected") == 1, output
    assert "FAIL: test_n_plus_one " in output
    assert "FAILED (failures=4, errors=2, skipped=1, expected failures=1)" in output
    for name in ("test_fails", "test_a_subtest_fails", "test_with_a_failing_cleanup"):
        assert output.count(f"FAIL: {name} ") == 1, output
    for name in ("test_errors", "test_after_set_up"):
        assert output.count(f"ERROR: {name} ") == 1, output
        assert f"FAIL: {name} " not in output
    assert "FAIL: test_skips " not in output
    assert "FAIL: test_expected_failure " not in output


PARALLEL_SKIP = """
from django.test import TestCase

from pytest_queryguard.django import QueryGuardTestCase
from shop import book_lines
from tests.django_project.library.seed import seed


class First({bases}):
    @classmethod
    def setUpTestData(cls):
        seed()

    def test_skips(self):
        book_lines()
        self.skipTest("not today")


class Second({bases}):
    @classmethod
    def setUpTestData(cls):
        seed()

    def {second}(self):
        book_lines()
        {second_body}
"""


@pytest.mark.parametrize("runner", ["QueryGuardRunner", "mixin"])
def test_a_test_skipped_in_a_parallel_worker_gets_no_n_plus_one_report(
    tmp_path: Path, runner: str
) -> None:
    # a --parallel worker's result keeps events, not lists. Only skips here:
    # a failure's traceback reaches the main process only with tblib, which
    # QueryGuardRunner leaves out of its own failures, the mixin cannot
    if sys.platform != "linux":
        pytest.skip("the workers fork on Linux only")
    mixin = runner == "mixin"
    cases = PARALLEL_SKIP.format(
        bases="QueryGuardTestCase, TestCase" if mixin else "TestCase",
        second="test_skips_too" if mixin else "test_n_plus_one",
        second_body='self.skipTest("nor today")' if mixin else "",
    )
    project = _project(tmp_path, cases, None)
    if mixin:
        _with_django_s_runner(project)
    output = _run(project, "--parallel=2").stderr
    assert "(2 processes)" in output or "Cloning test database" in output, output
    if mixin:
        assert _outcomes(output) == {
            "test_skips": "skipped",
            "test_skips_too": "skipped",
        }, output
        assert "OK (skipped=2)" in output, output
    else:
        assert _outcomes(output) == {
            "test_n_plus_one": "FAIL",
            "test_skips": "skipped",
        }, output
        assert output.count("queryguard: N+1 detected") == 1, output
        assert "FAILED (failures=1, skipped=1)" in output, output


def test_warn_mode_warns_and_passes(tmp_path: Path) -> None:
    project = _project(tmp_path, CASES, {"mode": "warn"})
    result = _run(project, "cases.test_books.Books.test_n_plus_one")
    assert result.returncode == 0, result.stderr
    assert "QueryGuardWarning: queryguard: N+1 detected" in result.stderr
    assert "Book.author was lazy-loaded 18 times" in result.stderr
    # at the test method
    assert "cases/test_books.py:18: QueryGuardWarning" in result.stderr


def test_warnings_survive_buffer_and_become_errors_with_w_error(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path, CASES, {"mode": "warn"})
    label = "cases.test_books.Books.test_n_plus_one"
    buffered = _run(project, "--buffer", label)
    assert buffered.returncode == 0, buffered.stderr
    assert "Book.author was lazy-loaded 18 times" in buffered.stderr
    escalated = _run(
        project,
        label,
        command=("-W", "error:queryguard:UserWarning", "-m", "django"),
    )
    assert escalated.returncode == 1, escalated.stderr
    assert "test_n_plus_one (" in escalated.stderr
    assert "QueryGuardWarning: queryguard: N+1 detected" in escalated.stderr


def test_the_command_line_mode_wins_over_the_settings(tmp_path: Path) -> None:
    project = _project(tmp_path, CASES, {"mode": "fail"})
    label = "cases.test_books.Books.test_n_plus_one"
    warned = _run(project, "--queryguard-mode=warn", label)
    assert warned.returncode == 0, warned.stderr
    assert "QueryGuardWarning" in warned.stderr
    off = _run(project, "--queryguard-mode=off", label)
    assert off.returncode == 0, off.stderr
    assert "queryguard" not in off.stderr


def test_ignore_patterns_from_the_settings(tmp_path: Path) -> None:
    project = _project(
        tmp_path,
        CASES,
        {"ignore": ["relationship-load Book.author", "repeated-statement *"]},
    )
    result = _run(
        project,
        "cases.test_books.Books.test_n_plus_one",
        "cases.test_books.Books.test_repeated",
    )
    assert result.returncode == 0, result.stderr
    assert "queryguard" not in result.stderr


COUNTING_SHOP = """
from tests.django_project.library.models import Book


def count_books():
    books = Book.objects.filter(author_id=1)
    return len(books)


def count_books_fixed():
    return Book.objects.filter(author_id=1).count()
"""

COUNTING_CASES = """
from django.test import TestCase

from counting import count_books, count_books_fixed
from tests.django_project.library.seed import seed


class Counting(TestCase):
    @classmethod
    def setUpTestData(cls):
        seed()

    def test_len(self):
        self.assertEqual(count_books(), 3)

    def test_count(self):
        self.assertEqual(count_books_fixed(), 3)

    def test_len_in_the_test(self):
        from tests.django_project.library.models import Book

        self.assertEqual(len(Book.objects.filter(author_id=1)), 3)
"""


@pytest.mark.parametrize("mode", ["off", "warn", "fail"])
def test_queryset_len_from_the_settings(tmp_path: Path, mode: str) -> None:
    project = _project(tmp_path, COUNTING_CASES, {"queryset_len": mode})
    (project / "counting.py").write_text(COUNTING_SHOP)
    result = _run(project)
    output = result.stderr
    assert _outcomes(output) == {
        "test_count": "ok",
        "test_len": "FAIL" if mode == "fail" else "ok",
        # test code is left out, as under pytest
        "test_len_in_the_test": "ok",
    }, output
    assert result.returncode == (1 if mode == "fail" else 0), output
    if mode == "off":
        assert "queryset-len" not in output
        return
    report = _failure(output, "test_len") if mode == "fail" else output
    assert "kind: queryset-len" in report
    assert "len(Book)" in report
    assert "counting.py:7 in count_books" in report
    assert "qs.count()" in report
    assert output.count("kind: queryset-len") == 1, output
    # the runner has no marker: the hint names its own ways to ignore
    assert 'QUERYGUARD["ignore"] = ["queryset-len len(Book)"]' in report
    assert "pytest.mark" not in report


def test_a_later_run_without_queryset_len_does_not_check(tmp_path: Path) -> None:
    project = _project(tmp_path, COUNTING_CASES, {"queryset_len": "fail"})
    (project / "counting.py").write_text(COUNTING_SHOP)
    # two runs in one process, the second with the check off
    (tmp_path / "twice.py").write_text(
        "import sys\n"
        "import django\n"
        "from django.core.management import call_command\n"
        "from django.test.utils import override_settings\n"
        "django.setup()\n"
        "label = 'cases.test_books.Counting.test_len'\n"
        "try:\n"
        "    call_command('test', label, verbosity=2)\n"
        "except SystemExit as exc:\n"
        "    print('first', exc.code, file=sys.stderr)\n"
        "with override_settings(QUERYGUARD={}):\n"
        "    try:\n"
        "        call_command('test', label, verbosity=2)\n"
        "    except SystemExit as exc:\n"
        "        print('second', exc.code, file=sys.stderr)\n"
        "    else:\n"
        "        print('second ok', file=sys.stderr)\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("QUERYGUARD_")}
    env["DJANGO_SETTINGS_MODULE"] = "qg_settings"
    env["PYTHONPATH"] = os.pathsep.join([str(project), str(ROOT)])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTHONWARNINGS", None)
    result = subprocess.run(
        [sys.executable, "twice.py"],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    output = result.stderr
    assert "first 1" in output, output
    assert "second ok" in output, output
    assert output.count("kind: queryset-len") == 1, output


def test_queryset_len_only_fails_in_fail_mode_even_with_fail_on(
    tmp_path: Path,
) -> None:
    project = _project(
        tmp_path,
        COUNTING_CASES,
        {"queryset_len": "warn", "fail_on": ["queryset-len"]},
    )
    (project / "counting.py").write_text(COUNTING_SHOP)
    result = _run(project, "cases.test_books.Counting.test_len")
    assert result.returncode == 0, result.stderr
    assert "QueryGuardWarning" in result.stderr
    assert "kind: queryset-len" in result.stderr


def test_test_code_and_fail_on(tmp_path: Path) -> None:
    label = "cases.test_books.Books.test_loop_in_the_test"
    project = _project(tmp_path, CASES, {"test_code": "fail"})
    result = _run(project, label)
    assert result.returncode == 1, result.stderr
    report = _failure(result.stderr, "test_loop_in_the_test")
    assert "first at cases/test_books.py:" in report
    (tmp_path / "qg_settings.py").write_text(
        (tmp_path / "qg_settings.py")
        .read_text()
        .replace(
            "QUERYGUARD = {'test_code': 'fail'}",
            "QUERYGUARD = {'test_code': 'warn'}",
        )
    )
    warned = _run(project, label)
    assert warned.returncode == 0, warned.stderr
    assert "QueryGuardWarning" in warned.stderr
    # fail_on: a repeated statement only warns
    (tmp_path / "qg_settings.py").write_text(
        (tmp_path / "qg_settings.py")
        .read_text()
        .replace(
            "QUERYGUARD = {'test_code': 'warn'}",
            "QUERYGUARD = {'fail_on': ['relationship-load']}",
        )
    )
    mixed = _run(
        project,
        "cases.test_books.Books.test_n_plus_one",
        "cases.test_books.Books.test_repeated",
    )
    assert _outcomes(mixed.stderr) == {
        "test_n_plus_one": "FAIL",
        "test_repeated": "ok",
    }, mixed.stderr
    assert "kind: repeated-statement" in mixed.stderr


DRIVEN = """
from django.test import TestCase

from shop import one_author
from tests.django_project.library.seed import seed


class Authors(TestCase):
    @classmethod
    def setUpTestData(cls):
        seed()

    def test_one_call_per_case(self):
        for pk in range(1, 7):
            self.assertTrue(one_author(pk))
"""


def test_a_loop_of_the_test_is_the_test_codes(tmp_path: Path) -> None:
    # the application gets one author per call: the repetition is the loop
    # of the test's, left out with the default test_code "off"
    project = _project(tmp_path, DRIVEN, None)
    result = _run(project)
    assert _outcomes(result.stderr) == {"test_one_call_per_case": "ok"}, result.stderr
    assert "QueryGuardWarning" not in result.stderr
    (tmp_path / "qg_settings.py").write_text(
        (tmp_path / "qg_settings.py").read_text()
        + "QUERYGUARD = {'test_code': 'warn'}\n"
    )
    warned = _run(project)
    assert warned.returncode == 0, warned.stderr
    assert "QueryGuardWarning" in warned.stderr
    assert "the same statement ran 6 times" in warned.stderr


PARALLEL = """
from django.test import TestCase, TransactionTestCase

from shop import book_lines, book_lines_fixed
from tests.django_project.library.seed import seed


class First(TestCase):
    @classmethod
    def setUpTestData(cls):
        seed()

    def test_n_plus_one(self):
        self.assertEqual(len(book_lines()), 18)

    def test_clean(self):
        self.assertEqual(len(book_lines_fixed()), 18)


class Second(TransactionTestCase):
    def setUp(self):
        seed()

    def test_n_plus_one_too(self):
        self.assertEqual(len(book_lines()), 18)

    def test_clean_too(self):
        self.assertEqual(len(book_lines_fixed()), 18)
"""


@pytest.mark.parametrize("start_method", ["fork", "spawn"])
def test_parallel(tmp_path: Path, start_method: str) -> None:
    if start_method == "fork" and sys.platform != "linux":
        pytest.skip("fork is the start method on Linux only")
    project = _project(tmp_path, PARALLEL, {"mode": "fail"})
    # the start method, set before Django's runner starts its pool
    (tmp_path / "start.py").write_text(
        "import multiprocessing, runpy, sys\n"
        "if __name__ == '__main__':  # not again in a spawned worker\n"
        f"    multiprocessing.set_start_method({start_method!r}, force=True)\n"
        "    sys.argv = ['django', *sys.argv[1:]]\n"
        "    runpy.run_module('django', run_name='__main__')\n"
    )

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return _run(project, "--parallel=2", *args, command=("start.py",))

    result = run()
    output = result.stderr
    assert result.returncode == 1, output
    assert "(2 processes)" in output or "Cloning test database" in output, output
    assert _outcomes(output) == {
        "test_clean": "ok",
        "test_clean_too": "ok",
        "test_n_plus_one": "FAIL",
        "test_n_plus_one_too": "FAIL",
    }, output
    assert output.count("Book.author was lazy-loaded 18 times") == 2, output
    # the command line reaches the workers
    warned = run("--queryguard-mode=warn")
    assert warned.returncode == 0, warned.stderr
    assert warned.stderr.count("QueryGuardWarning: queryguard: N+1 detected") == 2
    # escalated to errors in the workers: sent back without a traceback,
    # which cannot be pickled without tblib
    escalated = _run(
        project,
        "--parallel=2",
        "--queryguard-mode=warn",
        command=("-W", "error:queryguard:UserWarning", "start.py"),
    )
    assert escalated.returncode == 1, escalated.stderr
    assert "tblib" not in escalated.stdout + escalated.stderr
    assert _outcomes(escalated.stderr) == {
        "test_clean": "ok",
        "test_clean_too": "ok",
        "test_n_plus_one": "ERROR",
        "test_n_plus_one_too": "ERROR",
    }, escalated.stderr


MIXIN = """
from django.test import TestCase

from pytest_queryguard.django import QueryGuardTestCase
from shop import book_lines
from tests.django_project.library.seed import seed


class Guarded(QueryGuardTestCase, TestCase):
    @classmethod
    def setUpTestData(cls):
        seed()

    def test_guarded(self):
        self.assertEqual(len(book_lines()), 18)


class Unguarded(TestCase):
    @classmethod
    def setUpTestData(cls):
        seed()

    def test_unguarded(self):
        self.assertEqual(len(book_lines()), 18)
"""


def test_the_mixin_under_django_s_own_runner(tmp_path: Path) -> None:
    project = _project(tmp_path, MIXIN, None)
    settings = tmp_path / "qg_settings.py"
    settings.write_text(
        settings.read_text().replace(
            "pytest_queryguard.django.QueryGuardRunner",
            "django.test.runner.DiscoverRunner",
        )
    )
    result = _run(project)
    assert _outcomes(result.stderr) == {
        "test_guarded": "FAIL",
        "test_unguarded": "ok",
    }, result.stderr
    assert "Book.author was lazy-loaded 18 times" in result.stderr


SET_UP = """
from django.test import TestCase

from pytest_queryguard.django import QueryGuardTestCase
from shop import book_lines
from tests.django_project.library.seed import seed


class SetUpAndTearDown(QueryGuardTestCase, TestCase):
    @classmethod
    def setUpTestData(cls):
        seed()

    def setUp(self):
        book_lines()
        self.addCleanup(book_lines)
        if self._testMethodName == "test_skipped_in_set_up":
            self.skipTest("not today")

    def tearDown(self):
        book_lines()

    def test_set_up_only(self):
        # a cleanup the test method adds is tear-down too
        self.addCleanup(book_lines)

    def test_n_plus_one(self):
        self.assertEqual(len(book_lines()), 18)

    def test_skipped_in_set_up(self):
        raise AssertionError("not reached")
"""


@pytest.mark.parametrize("runner", ["QueryGuardRunner", "the mixin"])
def test_set_up_tear_down_and_cleanups_are_not_measured(
    tmp_path: Path, runner: str
) -> None:
    project = _project(tmp_path, SET_UP, None)
    if runner == "the mixin":
        settings = tmp_path / "qg_settings.py"
        settings.write_text(
            settings.read_text().replace(
                "pytest_queryguard.django.QueryGuardRunner",
                "django.test.runner.DiscoverRunner",
            )
        )
    result = _run(project)
    assert _outcomes(result.stderr) == {
        "test_n_plus_one": "FAIL",
        "test_set_up_only": "ok",
        "test_skipped_in_set_up": "skipped",
    }, result.stderr
    assert result.stderr.count("Book.author was lazy-loaded 18 times") == 1


def test_the_setting_measures_them_again(tmp_path: Path) -> None:
    project = _project(tmp_path, SET_UP, {"measure_unittest_setup": True})
    result = _run(
        project,
        "cases.test_books.SetUpAndTearDown.test_n_plus_one",
        "cases.test_books.SetUpAndTearDown.test_set_up_only",
    )
    assert _outcomes(result.stderr) == {
        "test_n_plus_one": "FAIL",
        "test_set_up_only": "FAIL",
    }, result.stderr


OWN_RUNNER = """
import unittest

from django.test.runner import ParallelTestSuite

from pytest_queryguard.django import QueryGuardRunner


class OwnResult(unittest.TextTestResult):
    def stopTestRun(self):
        super().stopTestRun()
        self.stream.writeln(f"own result: {self.testsRun} run")


class OwnTextRunner(unittest.TextTestRunner):
    # as xmlrunner's XMLTestRunner: its own result class when given none
    def __init__(self, *args, resultclass=None, **kwargs):
        super().__init__(*args, resultclass=resultclass or OwnResult, **kwargs)


class Runner(QueryGuardRunner):
    test_runner = OwnTextRunner


class PlainParallel(QueryGuardRunner):
    parallel_test_suite = ParallelTestSuite
"""


def _with_runner(tmp_path: Path, runner: str, cases: str = CASES) -> Path:
    project = _project(tmp_path, cases, None)
    (tmp_path / "own_runner.py").write_text(OWN_RUNNER)
    settings = tmp_path / "qg_settings.py"
    settings.write_text(
        settings.read_text().replace(
            "pytest_queryguard.django.QueryGuardRunner", f"own_runner.{runner}"
        )
    )
    return project


def test_a_test_runner_with_its_own_result_class(tmp_path: Path) -> None:
    project = _with_runner(tmp_path, "Runner")
    result = _run(
        project,
        "cases.test_books.Books.test_n_plus_one",
        "cases.test_books.Books.test_clean",
        "cases.test_books.Books.test_skipped",
    )
    output = result.stderr
    assert "own result: 3 run" in output, output
    assert _outcomes(output) == {
        "test_n_plus_one": "FAIL",
        "test_clean": "ok",
        "test_skipped": "skipped",
    }, output
    assert "Book.author was lazy-loaded 18 times" in output


def test_a_parallel_suite_that_does_not_measure_stops_the_run(
    tmp_path: Path,
) -> None:
    project = _with_runner(tmp_path, "PlainParallel", PARALLEL)
    result = _run(project, "--parallel=2")
    assert result.returncode != 0
    assert "must subclass pytest_queryguard.django.QueryGuardParallelTestSuite" in (
        result.stderr
    ), result.stderr
    assert "Creating test database" not in result.stderr


def test_bad_settings_stop_the_run(tmp_path: Path) -> None:
    project = _project(tmp_path, CASES, {"mode": "loud"})
    result = _run(project)
    assert result.returncode != 0
    assert "ImproperlyConfigured: QUERYGUARD['mode'] must be one of" in result.stderr
    assert "Creating test database" not in result.stderr


# --- the settings, in this process ------------------------------------------


def test_read_config_defaults_match_the_plugin() -> None:
    config = qg_django.read_config(None)
    assert config == qg_django.Config()
    assert config.mode == "fail"
    assert config.relationship_threshold == 2
    assert config.repeat_threshold == 5
    assert config.test_code == "off"
    assert config.queryset_len == "off"
    assert config.max_events == 10_000
    assert config.measure_unittest_setup is False
    assert qg_django.DEFAULT_MAX_EVENTS == plugin.DEFAULT_MAX_EVENTS


def test_read_config_values_and_precedence() -> None:
    config = qg_django.read_config(
        {
            "mode": " WARN ",
            "repeat_threshold": "4",
            "small_repeat_threshold": 2,
            "write_loop_threshold": 0,
            "scope": "session",
            "test_code": "fail",
            "fail_on": "relationship-load\n# a comment\n",
            "ignore": ["repeated-statement *", ""],
            "max_events": 0,
            "measure_unittest_setup": True,
        },
        {"mode": "off", "scope": None},
    )
    assert config.mode == "off"
    assert config.repeat_threshold == 4
    assert config.small_repeat_threshold == 2
    assert config.write_loop_threshold is None
    assert config.scope == "session"
    assert config.test_code == "fail"
    assert config.fail_on == ("relationship-load",)
    assert [rule.kind for rule in config.ignore] == ["repeated-statement"]
    assert config.max_events is None
    assert config.measure_unittest_setup is True


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ([], "QUERYGUARD must be a dict"),
        ({"sarif": "x"}, "unknown option(s) 'sarif'"),
        ({"update_baseline": True}, "unknown option(s) 'update_baseline'"),
        ({"baseline": 1}, "QUERYGUARD['baseline'] must be a path, got 1"),
        ({"baseline": " "}, "QUERYGUARD['baseline'] must be a path"),
        ({"json": 1}, "QUERYGUARD['json'] must be a path, got 1"),
        ({"json": ""}, "QUERYGUARD['json'] must be a path"),
        ({"repeat_threshold": 1}, "must be an integer >= 2, got 1"),
        ({"repeat_threshold": True}, "must be an integer >= 2, got True"),
        ({"write_loop_threshold": 1}, "must be 0 or an integer >= 2"),
        ({"small_repeat_threshold": 5}, "must be lower than repeat_threshold (5)"),
        ({"scope": "request"}, "must be one of test, session"),
        ({"fail_on": ["no-such-kind"]}, "QUERYGUARD['fail_on']"),
        ({"fail_on": [1]}, "must be a list of strings"),
        ({"ignore": ["relationship-load"]}, "QUERYGUARD['ignore']"),
        ({"max_events": -1}, "must be an integer >= 0"),
        ({"queryset_len": "on"}, "must be one of off, warn, fail"),
        ({"measure_unittest_setup": "yes"}, "must be True or False, got 'yes'"),
    ],
)
def test_read_config_rejects(raw: Any, message: str) -> None:
    with pytest.raises(ImproperlyConfigured) as caught:
        qg_django.read_config(raw)
    assert message in str(caught.value)


def test_the_result_class_of_a_custom_test_runner_is_kept() -> None:
    import unittest

    class Result(unittest.TextTestResult):
        pass

    class TextRunner(unittest.TextTestRunner):
        resultclass = Result

    class Runner(qg_django.QueryGuardRunner):
        test_runner = TextRunner

    resultclass = Runner(verbosity=0).get_resultclass()
    assert issubclass(resultclass, Result)
    assert resultclass.startTest is not Result.startTest


# --- the baseline -------------------------------------------------------------

BASELINE_CASES = """
import unittest

from django.test import TestCase

from shop import authors_one_by_one, book_lines, book_lines_fixed
from tests.django_project.library.seed import seed


class Books(TestCase):
    @classmethod
    def setUpTestData(cls):
        seed()

    def test_known(self):
        self.assertEqual(len(book_lines()), 18)

    def test_new(self):
        self.assertEqual(len(authors_one_by_one(range(1, 7))), 6)

    def test_clean(self):
        self.assertEqual(len(book_lines_fixed()), 18)

    @unittest.skip("skipped")
    def test_skipped(self):
        book_lines()
"""

KNOWN = ("relationship-load", "Book.author", "shop.py", "book_lines")
GONE = ("relationship-load", "Book.publisher", "shop.py", "gone")


def _entries(path: Path) -> set[tuple[Any, ...]]:
    return set(baselines.load(path))


def test_baselined_findings_pass_and_new_ones_fail(tmp_path: Path) -> None:
    project = _project(tmp_path, BASELINE_CASES, {"baseline": "qg-baseline.json"})
    baselines.write(project / "qg-baseline.json", [KNOWN, GONE])
    result = _run(project)
    output = result.stderr
    assert result.returncode == 1, output
    assert _outcomes(output) == {
        "test_clean": "ok",
        "test_known": "ok",
        "test_new": "FAIL",
        "test_skipped": "skipped",
    }, output
    assert "kind: repeated-statement" in _failure(output, "test_new")
    assert "Book.author was lazy-loaded" not in output
    # the stale entry, as the plugin reports it
    assert "queryguard: stale baseline entries" in output
    assert (
        "1 baseline entry in qg-baseline.json matched no finding in this run:\n"
        "  relationship-load Book.publisher (shop.py, gone)\n"
        "They are fixed, or this run did not cover them. After a full run, "
        "prune them with --queryguard-update-baseline."
    ) in output, output
    # a run of some tests lists only the entries of the tests that ran
    some = _run(project, "cases.test_books.Books.test_known")
    assert some.returncode == 0, some.stderr
    assert "stale" not in some.stderr
    # an entry of a test that ran and found nothing is stale there too; one
    # of a skipped test is not: it did not run
    baselines.write(
        project / "qg-baseline.json",
        [
            KNOWN,
            ("repeated-statement", "SELECT 1", "cases/test_books.py", "test_clean"),
            ("repeated-statement", "SELECT 1", "cases/test_books.py", "test_skipped"),
        ],
    )
    clean = _run(
        project,
        "cases.test_books.Books.test_clean",
        "cases.test_books.Books.test_skipped",
    )
    assert clean.returncode == 0, clean.stderr
    assert "1 baseline entry in qg-baseline.json matched no finding" in clean.stderr
    assert "(cases/test_books.py, test_clean)" in clean.stderr


def test_update_writes_the_baseline_and_the_next_run_passes(tmp_path: Path) -> None:
    project = _project(tmp_path, BASELINE_CASES, {"baseline": "qg-baseline.json"})
    path = project / "qg-baseline.json"
    updated = _run(project, "--queryguard-update-baseline")
    output = updated.stderr
    assert updated.returncode == 0, output
    assert set(_outcomes(output).values()) == {"ok", "skipped"}, output
    assert "queryguard: baseline updated" in output
    assert "qg-baseline.json: 2 entries (2 added, 0 removed)" in output
    entries = _entries(path)
    assert KNOWN in entries
    assert {entry[0] for entry in entries} == {
        "relationship-load",
        "repeated-statement",
    }
    first = path.read_bytes()
    # the next run passes, with no stale entry
    again = _run(project)
    assert again.returncode == 0, again.stderr
    assert "stale" not in again.stderr
    # an update over an unchanged suite writes the same bytes
    assert _run(project, "--queryguard-update-baseline").returncode == 0
    assert path.read_bytes() == first
    # a run of some tests keeps the entries of the tests it did not run
    some = _run(
        project, "--queryguard-update-baseline", "cases.test_books.Books.test_clean"
    )
    assert some.returncode == 0, some.stderr
    assert "qg-baseline.json: 2 entries (0 added, 0 removed)" in some.stderr
    assert "this run did not cover the whole suite" in some.stderr
    assert path.read_bytes() == first
    # so does a run with a pattern of its own, which may leave out files
    pattern = _run(project, "--queryguard-update-baseline", "-p", "test_none*.py")
    assert pattern.returncode == 0, pattern.stderr
    assert "this run did not cover the whole suite" in pattern.stderr
    assert path.read_bytes() == first


def test_update_replaces_an_unusable_file_and_refuses_a_stopped_run(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path, CASES, {"baseline": "qg-baseline.json"})
    path = project / "qg-baseline.json"
    path.write_text("not json")
    # --failfast stops at the first failure: the file stays as it was
    stopped = _run(project, "--queryguard-update-baseline", "--failfast")
    assert stopped.returncode == 1, stopped.stderr
    assert (
        "queryguard baseline not updated: the run stopped early or "
        "measurement failed" in stopped.stderr
    ), stopped.stderr
    assert path.read_text() == "not json"
    updated = _run(project, "--queryguard-update-baseline")
    # test_fails_on_its_own fails on its own; its findings are not analysed
    assert updated.returncode == 1, updated.stderr
    assert "queryguard: baseline updated" in updated.stderr
    assert "replaced an unusable file (qg-baseline.json is not valid JSON" in (
        updated.stderr
    )
    assert _entries(path)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (
            None,
            (
                "baseline file qg-baseline.json does not exist; create it with "
                "--queryguard-update-baseline"
            ),
        ),
        ("not json", "qg-baseline.json is not valid JSON"),
        ('{"version": 2, "findings": []}', "qg-baseline.json has version 2"),
    ],
)
def test_an_unusable_baseline_stops_the_run(
    tmp_path: Path, content: str | None, message: str
) -> None:
    project = _project(tmp_path, CASES, {"baseline": "qg-baseline.json"})
    if content is not None:
        (project / "qg-baseline.json").write_text(content)
    result = _run(project)
    assert result.returncode != 0
    assert f"ImproperlyConfigured: QUERYGUARD['baseline']: {message}" in (
        result.stderr
    ), result.stderr
    assert "Creating test database" not in result.stderr


def test_update_needs_a_baseline_and_measurement(tmp_path: Path) -> None:
    project = _project(tmp_path, CASES, None)
    result = _run(project, "--queryguard-update-baseline")
    assert result.returncode != 0
    assert "--queryguard-update-baseline needs QUERYGUARD['baseline']" in (
        result.stderr
    ), result.stderr
    off = tmp_path / "off"
    off.mkdir()
    project = _project(off, CASES, {"baseline": "b.json", "mode": "off"})
    result = _run(project, "--queryguard-update-baseline")
    assert result.returncode != 0
    assert "--queryguard-update-baseline cannot run with measurement off" in (
        result.stderr
    ), result.stderr


def test_one_file_for_pytest_and_the_runner(tmp_path: Path) -> None:
    project = _project(tmp_path, BASELINE_CASES, {"baseline": "runner.json"})
    (project / "pytest.ini").write_text("[pytest]\n")
    under_pytest = _pytest(
        project, "--queryguard-baseline=pytest.json", "--queryguard-update-baseline"
    )
    assert under_pytest.returncode == 0, under_pytest.stdout + under_pytest.stderr
    assert "pytest.json: 2 entries" in under_pytest.stdout, under_pytest.stdout
    assert _run(project, "--queryguard-update-baseline").returncode == 0
    assert (project / "pytest.json").read_bytes() == (
        project / "runner.json"
    ).read_bytes()
    # the pytest file works under the runner
    (project / "qg_settings.py").write_text(
        (project / "qg_settings.py").read_text().replace("runner.json", "pytest.json")
    )
    result = _run(project)
    assert result.returncode == 0, result.stderr
    assert "stale" not in result.stderr


PARALLEL_BASELINE = """
from django.test import TestCase, TransactionTestCase

from shop import authors_one_by_one, book_lines
from tests.django_project.library.seed import seed


class First(TestCase):
    @classmethod
    def setUpTestData(cls):
        seed()

    def test_n_plus_one(self):
        self.assertEqual(len(book_lines()), 18)


class Second(TransactionTestCase):
    def setUp(self):
        seed()

    def test_repeated(self):
        self.assertEqual(len(authors_one_by_one(range(1, 7))), 6)
"""


@pytest.mark.parametrize("start_method", ["fork", "spawn"])
def test_the_baseline_with_parallel(tmp_path: Path, start_method: str) -> None:
    if start_method == "fork" and sys.platform != "linux":
        pytest.skip("fork is the start method on Linux only")
    project = _project(tmp_path, PARALLEL_BASELINE, {"baseline": "qg-baseline.json"})
    (tmp_path / "start.py").write_text(
        "import multiprocessing, runpy, sys\n"
        "if __name__ == '__main__':  # not again in a spawned worker\n"
        f"    multiprocessing.set_start_method({start_method!r}, force=True)\n"
        "    sys.argv = ['django', *sys.argv[1:]]\n"
        "    runpy.run_module('django', run_name='__main__')\n"
    )
    path = project / "qg-baseline.json"

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return _run(project, "--parallel=2", *args, command=("start.py",))

    # the main process writes the findings of every worker
    updated = run("--queryguard-update-baseline")
    assert updated.returncode == 0, updated.stderr
    assert "(2 processes)" in updated.stderr or (
        "Cloning test database" in updated.stderr
    ), updated.stderr
    assert "qg-baseline.json: 2 entries (2 added, 0 removed)" in updated.stderr
    serial = _entries(path)
    assert {entry[0] for entry in serial} == {"relationship-load", "repeated-statement"}
    # each worker filters with the file; the stale list sees every worker
    path.write_text(baselines.dumps([*serial, GONE]))
    result = run()
    assert result.returncode == 0, result.stderr
    assert set(_outcomes(result.stderr).values()) == {"ok"}, result.stderr
    assert "1 baseline entry in qg-baseline.json matched no finding" in result.stderr
    assert "relationship-load Book.publisher (shop.py, gone)" in result.stderr


# --- the JSON report ----------------------------------------------------------

JSON_CASES = """
import unittest

from django.test import TestCase

from shop import authors_one_by_one, book_lines, book_lines_fixed
from tests.django_project.library.seed import seed


class Books(TestCase):
    @classmethod
    def setUpTestData(cls):
        seed()

    def test_n_plus_one(self):
        self.assertEqual(len(book_lines()), 18)

    def test_repeated(self):
        self.assertEqual(len(authors_one_by_one(range(1, 7))), 6)

    def test_clean(self):
        self.assertEqual(len(book_lines_fixed()), 18)

    def test_fails_on_its_own(self):
        book_lines()
        self.assertEqual(1, 2)

    def test_subtests(self):
        for pk in (1, 2):
            with self.subTest(pk=pk):
                self.assertTrue(book_lines_fixed())

    def test_skipped_inside(self):
        book_lines_fixed()
        self.skipTest("skipped inside")

    @unittest.skip("skipped")
    def test_skipped(self):
        book_lines()


@unittest.skip("skipped class")
class Skipped(TestCase):
    def test_never(self):
        book_lines()
"""

# pytest's node ids of JSON_CASES' tests that reach the call phase: a test
# skipped by its decorator does, one of a skipped class does not
JSON_IDS = [
    f"cases/test_books.py::Books::{name}"
    for name in (
        "test_clean",
        "test_fails_on_its_own",
        "test_n_plus_one",
        "test_repeated",
        "test_skipped",
        "test_skipped_inside",
        "test_subtests",
    )
]


def _json(path: Path) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return doc


def _untimed(doc: dict[str, Any]) -> dict[str, Any]:
    """The tests of a JSON document without the database times, which vary."""
    return {
        nodeid: {**entry, "db_time": None} for nodeid, entry in doc["tests"].items()
    }


def test_the_json_report_has_each_test_under_its_pytest_id(tmp_path: Path) -> None:
    project = _project(
        tmp_path, JSON_CASES, {"json": "qg.json", "baseline": "qg-baseline.json"}
    )
    baselines.write(project / "qg-baseline.json", [KNOWN])
    result = _run(project)
    output = result.stderr
    assert result.returncode == 1, output
    assert "queryguard: JSON written\nqg.json: 7 tests\n" in output, output
    doc = _json(project / "qg.json")
    assert doc["format"] == 1
    assert doc["tool"]["name"] == "pytest-queryguard"
    assert doc["complete"] is True
    tests = doc["tests"]
    assert list(tests) == JSON_IDS
    for entry in tests.values():
        assert entry["truncated"] is False
        assert entry["max_queries_marker"] is False
        assert entry["db_time"] is None or entry["db_time"] >= 0
    known = tests["cases/test_books.py::Books::test_n_plus_one"]
    assert known["statements"] == 19
    assert known["by_verb"] == {"select": 19}
    [finding] = known["findings"]
    assert (finding["kind"], finding["label"], finding["file"]) == KNOWN[:3]
    assert finding["function"] == "book_lines"
    assert finding["count"] == 18
    assert finding["baselined"] is True
    assert finding["message"].startswith("Book.author was lazy-loaded 18 times")
    assert finding["stack"] == [
        {
            "file": "cases/test_books.py",
            "function": "test_n_plus_one",
            "line": 16,
        }
    ]
    new = tests["cases/test_books.py::Books::test_repeated"]["findings"]
    assert [(f["kind"], f["baselined"]) for f in new] == [("repeated-statement", False)]
    clean = tests["cases/test_books.py::Books::test_clean"]
    assert (clean["statements"], clean["findings"]) == (1, [])
    # a test that fails on its own is counted, as under pytest
    assert (
        tests["cases/test_books.py::Books::test_fails_on_its_own"]["statements"] == 19
    )
    # the subtests are one test, as under pytest
    assert tests["cases/test_books.py::Books::test_subtests"]["statements"] == 2
    skipped = tests["cases/test_books.py::Books::test_skipped"]
    assert (skipped["statements"], skipped["by_verb"]) == (0, {})
    # the compare and trend tools read it
    path = str(project / "qg.json")
    assert compare.main([path, path]) == 0
    assert trend.main([path, path, "--format", "text"]) == 0
    # the command line wins over the settings
    other = _run(
        project, "--queryguard-json=other.json", "cases.test_books.Books.test_clean"
    )
    assert other.returncode == 0, other.stderr
    assert "queryguard: JSON written\nother.json: 1 test\n" in other.stderr
    assert list(_json(project / "other.json")["tests"]) == [
        "cases/test_books.py::Books::test_clean"
    ]
    # with measurement off nothing is measured, as under pytest
    off = _run(
        project,
        "--queryguard-mode=off",
        "--queryguard-json=off.json",
        "cases.test_books.Books.test_clean",
    )
    assert off.returncode == 0, off.stderr
    doc = _json(project / "off.json")
    assert (doc["complete"], doc["tests"]) == (True, {})


def test_the_json_report_is_the_one_pytest_writes(tmp_path: Path) -> None:
    project = _project(tmp_path, JSON_CASES, {"json": "runner.json"})
    (project / "pytest.ini").write_text("[pytest]\n")
    under_pytest = _pytest(project, "--queryguard-json=pytest.json")
    assert under_pytest.returncode == 1, under_pytest.stdout + under_pytest.stderr
    assert "pytest.json: 7 tests" in under_pytest.stdout, under_pytest.stdout
    assert _run(project).returncode == 1
    by_pytest = _json(project / "pytest.json")
    by_runner = _json(project / "runner.json")
    assert by_pytest["complete"] is by_runner["complete"] is True
    assert list(by_runner["tests"]) == JSON_IDS
    assert _untimed(by_runner) == _untimed(by_pytest)
    # so a project can compare a run of either with the other
    result = compare.compare(
        compare.load(project / "pytest.json"), compare.load(project / "runner.json")
    )
    assert (result.more, result.fewer, result.new, result.fixed) == ([], [], [], [])
    assert result.compared_tests == 7
    assert (result.added_tests, result.removed_tests) == (0, 0)


@pytest.mark.parametrize("start_method", ["fork", "spawn"])
def test_the_json_report_with_parallel(tmp_path: Path, start_method: str) -> None:
    if start_method == "fork" and sys.platform != "linux":
        pytest.skip("fork is the start method on Linux only")
    project = _project(tmp_path, PARALLEL_BASELINE, {"baseline": "qg-baseline.json"})
    baselines.write(project / "qg-baseline.json", [KNOWN])
    # the start method, set as Python starts, so that serial and parallel
    # runs both start with -m django (a script of the project would be on
    # the findings' stack until the walk stops at unittest, #446)
    (tmp_path / "sitecustomize.py").write_text(
        "import multiprocessing\n"
        f"multiprocessing.set_start_method({start_method!r}, force=True)\n"
    )
    serial = _run(project, "--queryguard-json=serial.json")
    assert serial.returncode == 1, serial.stderr
    # the command line reaches the workers; the main process writes the file
    parallel = _run(project, "--parallel=2", "--queryguard-json=parallel.json")
    output = parallel.stderr
    assert parallel.returncode == 1, output
    assert "(2 processes)" in output or "Cloning test database" in output, output
    assert "queryguard: JSON written\nparallel.json: 2 tests\n" in output, output
    by_serial = _json(project / "serial.json")
    by_parallel = _json(project / "parallel.json")
    assert by_parallel["complete"] is True
    assert _untimed(by_parallel) == _untimed(by_serial)
    assert [
        [f["baselined"] for f in entry["findings"]]
        for entry in by_parallel["tests"].values()
    ] == [[True], [False]]


INTERRUPTED = """
from django.test import TestCase


class Interrupted(TestCase):
    def test_interrupt(self):
        raise KeyboardInterrupt
"""


def test_the_json_report_of_a_run_that_stopped_is_incomplete(tmp_path: Path) -> None:
    project = _project(
        tmp_path, JSON_CASES, {"json": "qg.json", "baseline": "qg-baseline.json"}
    )
    baselines.write(project / "qg-baseline.json", [KNOWN])
    before = (project / "qg-baseline.json").read_bytes()
    path = project / "qg.json"
    incomplete = "(incomplete: the run stopped early or measurement failed)"
    stopped = _run(project, "--failfast")
    assert stopped.returncode == 1, stopped.stderr
    assert incomplete in stopped.stderr, stopped.stderr
    doc = _json(path)
    assert doc["complete"] is False
    assert 0 < len(doc["tests"]) < len(JSON_IDS)
    # a test module that did not import: its tests did not run
    broken = project / "cases" / "test_broken.py"
    broken.write_text("import no_such_module\n")
    result = _run(project)
    assert result.returncode == 1, result.stderr
    assert incomplete in result.stderr, result.stderr
    assert _json(path)["complete"] is False
    assert list(_json(path)["tests"]) == JSON_IDS
    broken.unlink()
    # Ctrl-C: the tests so far are written
    (project / "cases" / "test_interrupted.py").write_text(INTERRUPTED)
    path.unlink()
    interrupted = _run(
        project,
        "--queryguard-update-baseline",
        "cases.test_books.Books.test_clean",
        "cases.test_interrupted",
    )
    assert interrupted.returncode != 0, interrupted.stderr
    assert "KeyboardInterrupt" in interrupted.stderr
    assert incomplete in interrupted.stderr, interrupted.stderr
    # an update says it did not write the baseline
    assert "queryguard baseline not updated: the run was interrupted" in (
        interrupted.stderr
    )
    assert (project / "qg-baseline.json").read_bytes() == before
    doc = _json(path)
    assert doc["complete"] is False
    assert "cases/test_books.py::Books::test_clean" in doc["tests"]


def test_a_bad_json_path(tmp_path: Path) -> None:
    project = _project(tmp_path, JSON_CASES, {"json": 1})
    result = _run(project)
    assert result.returncode != 0
    assert "ImproperlyConfigured: QUERYGUARD['json'] must be a path, got 1" in (
        result.stderr
    ), result.stderr
    assert "Creating test database" not in result.stderr
    (project / "qg_settings.py").write_text(
        (project / "qg_settings.py").read_text().replace("QUERYGUARD = ", "# ")
    )
    empty = _run(project, "--queryguard-json= ")
    assert empty.returncode != 0
    assert "ImproperlyConfigured: --queryguard-json needs a path" in empty.stderr, (
        empty.stderr
    )
    # a file that cannot be written is reported; the run's outcome stays
    (project / "taken").mkdir()
    taken = _run(
        project, "--queryguard-json=taken", "cases.test_books.Books.test_clean"
    )
    assert taken.returncode == 0, taken.stderr
    assert "queryguard: JSON\nqueryguard JSON could not write taken: " in (
        taken.stderr
    ), taken.stderr


def test_prune_removes_stale_entries_only_after_a_passing_run(tmp_path: Path) -> None:
    # without the skipped test: a skip alone keeps the file (below)
    cases = BASELINE_CASES.replace('    @unittest.skip("skipped")\n', "")
    project = _project(tmp_path, cases, {"baseline": "qg-baseline.json"})
    path = project / "qg-baseline.json"
    # test_new's N+1 is not in the baseline: the run fails, the file stays
    baselines.write(path, [KNOWN, GONE])
    before = path.read_bytes()
    failing = _run(project, "--queryguard-prune-baseline")
    assert failing.returncode == 1, failing.stderr
    assert "queryguard baseline not pruned: the run did not pass" in failing.stderr
    assert "queryguard: stale baseline entries" in failing.stderr
    assert path.read_bytes() == before
    # with every finding in the baseline, the run passes and GONE goes
    assert _run(project, "--queryguard-update-baseline").returncode == 0
    full = _entries(path)
    baselines.write(path, [*full, GONE])
    pruned = _run(project, "--queryguard-prune-baseline")
    assert pruned.returncode == 0, pruned.stderr
    assert "queryguard: baseline pruned" in pruned.stderr
    assert "qg-baseline.json: 2 entries (0 added, 1 removed)" in pruned.stderr
    assert _entries(path) == full
    again = _run(project, "--queryguard-prune-baseline")
    assert "nothing to prune, 2 entries still occur" in again.stderr
    both = _run(project, "--queryguard-prune-baseline", "--queryguard-update-baseline")
    assert both.returncode != 0
    assert "cannot run together" in both.stderr


def test_prune_keeps_the_file_when_a_test_was_skipped(tmp_path: Path) -> None:
    project = _project(tmp_path, BASELINE_CASES, {"baseline": "qg-baseline.json"})
    path = project / "qg-baseline.json"
    assert _run(project, "--queryguard-update-baseline").returncode == 0
    baselines.write(path, [*_entries(path), GONE])
    before = path.read_bytes()
    result = _run(project, "--queryguard-prune-baseline")
    assert result.returncode == 0, result.stderr
    assert (
        "queryguard baseline not pruned: 1 test was skipped or expected to fail"
        in result.stderr
    )
    assert path.read_bytes() == before
