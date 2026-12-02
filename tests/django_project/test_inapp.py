"""The in-app mode for Django: QueryGuardMiddleware, watch() and track().

Requests go through Django's test clients with the middleware first in
MIDDLEWARE. Each test runs twice: with the plugin's own measurement of the
test running too (as in any test of this suite), and without it, as on a
development server, where only the in-app unit records.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured, MiddlewareNotUsed
from django.test import override_settings

from pytest_queryguard import collector as collectors
from pytest_queryguard import django_backend
from pytest_queryguard.app import RequestReport, _core, track
from pytest_queryguard.app import django as qg_django

from .library.models import Book

pytestmark = [
    pytest.mark.allow_nplusone,
    pytest.mark.usefixtures("seeded"),
    pytest.mark.django_db(transaction=True),
]

MIDDLEWARE = "pytest_queryguard.app.django.QueryGuardMiddleware"
REL = "relationship-load"
REPEAT = "repeated-statement"


@pytest.fixture(autouse=True)
def clean_state() -> Iterator[None]:
    _core._reset_for_tests()
    yield
    qg_django.unwatch()
    _core._reset_for_tests()


@pytest.fixture(params=["plugin", "alone"])
def plugin(request: pytest.FixtureRequest) -> Iterator[str]:
    """With the plugin's measurement of the test, or without (a dev server)."""
    if request.param == "plugin":
        yield request.param
        return
    with _without_plugin():
        yield request.param


@contextmanager
def _without_plugin() -> Iterator[None]:
    saved = list(collectors._stack)
    collectors._stack.clear()
    collectors._rebuild()
    try:
        yield
    finally:
        collectors._stack[:] = saved
        collectors._rebuild()


@contextmanager
def enabled(**options: Any) -> Iterator[list[RequestReport]]:
    """The middleware first in MIDDLEWARE, on; yields the reports with problems."""
    from django.conf import settings

    reports: list[RequestReport] = []
    config = {"enabled": True, "report": reports.append, **options}
    with override_settings(
        DEBUG=True,
        QUERYGUARD_APP=config,
        MIDDLEWARE=[MIDDLEWARE, *settings.MIDDLEWARE],
    ):
        yield reports


def _kinds(report: RequestReport) -> set[tuple[str, str]]:
    return {(f.kind, f.label) for f in report.findings}


# --- requests ------------------------------------------------------------------


def test_n_plus_one_in_a_view(plugin: str, client: Any) -> None:
    with enabled() as reports:
        assert client.get("/books/").status_code == 200
    (report,) = reports
    assert report.name == "GET /books/"
    assert report.route == "/books/"
    assert report.status == 200
    assert (REL, "Book.author") in _kinds(report)
    finding = next(f for f in report.findings if f.kind == REL)
    assert finding.file is not None and finding.file.endswith("library/views.py")
    assert finding.function == "book_titles"
    assert "select_related" in report.message


def test_a_fixed_view_reports_nothing(plugin: str, client: Any) -> None:
    with enabled() as reports:
        assert client.get("/api/books-fixed/").status_code == 200
    assert reports == []


def test_log_report(plugin: str, client: Any, caplog: pytest.LogCaptureFixture) -> None:
    with enabled(report="log"), caplog.at_level(logging.WARNING):
        client.get("/books/")
    records = [r for r in caplog.records if r.name == "pytest_queryguard.app"]
    assert len(records) == 1
    assert "GET /books/" in records[0].getMessage()
    assert "Book.author" in records[0].getMessage()


def test_repeated_statements(plugin: str, client: Any) -> None:
    with enabled(repeat_threshold=3) as reports:
        client.get("/books/three/")
    (report,) = reports
    assert {kind for kind, _ in _kinds(report)} == {REPEAT}
    assert report.statement_count == 3


def test_route_budget(plugin: str, client: Any) -> None:
    with enabled(budgets={"GET /books/<int:pk>/": 1}) as reports:
        client.get("/books/2/")
        client.get("/books/three/")  # another route: no budget
    (report,) = reports
    assert report.route == "/books/<int:pk>/"
    assert report.path == "/books/2/"
    assert report.budget == 1
    assert report.over_budget
    assert report.statement_count == 2


def test_requests_are_units_of_their_own(plugin: str, client: Any) -> None:
    """One lazy load per request is no N+1, however many requests."""
    with enabled(default_budget=0) as reports:
        for pk in (1, 2, 3):
            client.get(f"/books/{pk}/")
    assert [r.statement_count for r in reports] == [2, 2, 2]
    assert all(r.findings == () for r in reports)


def test_a_template_rendered_after_the_view(plugin: str, client: Any) -> None:
    with enabled() as reports:
        client.get("/books/later/")
    (report,) = reports
    assert (REL, "Book.author") in _kinds(report)


def test_a_streamed_body_counts(plugin: str, client: Any) -> None:
    with enabled(default_budget=0) as reports:
        response = client.get("/stream/1/")
        assert reports == []  # not before the body is read
        assert b"".join(response.streaming_content)
        response.close()
    (report,) = reports
    assert report.statement_count == 1


def test_a_streamed_body_closed_early_ends_its_unit(client: Any) -> None:
    with enabled(panel=True):
        response = client.get("/stream/1/")
        response.close()
        data = client.get("/_queryguard/requests.json", HTTP_HOST="localhost")
    (report,) = json.loads(data.content)["requests"]
    assert report["path"] == "/stream/1/"
    assert report["statement_count"] == 0


def test_a_file_response(plugin: str, client: Any) -> None:
    with enabled(default_budget=0) as reports:
        response = client.get("/file/1/")
        assert b"".join(response.streaming_content)
        response.close()
    (report,) = reports
    assert report.route == "/file/<int:pk>/"


def test_a_failing_view_is_reported_as_500(plugin: str, client: Any) -> None:
    with enabled(default_budget=0) as reports:
        response = client.get("/stream/broken/1/")
        with pytest.raises(RuntimeError, match="body bug"):
            b"".join(response.streaming_content)
        response.close()
    (report,) = reports
    assert report.statement_count == 1


def test_warn_under_an_error_filter_fails_the_request(client: Any) -> None:
    from pytest_queryguard.app import QueryGuardAppWarning

    client.raise_request_exception = False
    with enabled(report="warn"), warnings.catch_warnings():
        warnings.simplefilter("error", QueryGuardAppWarning)
        response = client.get("/books/")
    assert response.status_code == 500


def test_warn_under_an_error_filter_after_a_streamed_body(
    client: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """The response has started: logged at ERROR, as the WSGI middleware does."""
    from pytest_queryguard.app import QueryGuardAppWarning

    with enabled(report="warn", default_budget=0), warnings.catch_warnings():
        warnings.simplefilter("error", QueryGuardAppWarning)
        response = client.get("/stream/1/")
        with caplog.at_level(logging.ERROR):
            assert b"".join(response.streaming_content)
        response.close()
    assert "QueryGuardAppWarning" in caplog.text


def test_sampled_out_requests_are_not_measured(client: Any) -> None:
    with enabled(default_budget=0, sample_rate=0.0) as reports:
        client.get("/books/")
    assert reports == []


# --- async ----------------------------------------------------------------------


def test_async_views(plugin: str) -> None:
    from django.test import AsyncClient

    async def request() -> int:
        return (await AsyncClient().get("/async/books/six/")).status_code

    with enabled() as reports:
        assert asyncio.run(request()) == 200
    (report,) = reports
    assert report.statement_count == 6
    finding = next(f for f in report.findings if f.kind == REPEAT)
    assert finding.function == "six_books_async"


def test_concurrent_async_requests_do_not_mix(plugin: str) -> None:
    from django.test import AsyncClient

    async def requests() -> None:
        client = AsyncClient()
        responses = await asyncio.gather(
            client.get("/async/books/six/"),
            *(client.get(f"/stream/async/{pk}/") for pk in (1, 2, 3)),
        )
        for response in responses:
            if response.streaming:
                assert b"".join([p async for p in response.streaming_content])
                await asyncio.to_thread(response.close)

    with enabled(default_budget=0) as reports:
        asyncio.run(requests())
    counts = sorted((r.path, r.statement_count) for r in reports)
    assert counts == [
        ("/async/books/six/", 6),
        ("/stream/async/1/", 1),
        ("/stream/async/2/", 1),
        ("/stream/async/3/", 1),
    ]


# --- threads ------------------------------------------------------------------


def test_threaded_requests_do_not_mix(plugin: str) -> None:
    """As on runserver: each request in a thread of its own."""
    from django.test import Client

    errors: list[BaseException] = []

    def get(path: str) -> None:
        try:
            Client().get(path)
        except BaseException as exc:  # noqa: BLE001  # reported below
            errors.append(exc)

    with enabled(default_budget=0) as reports:
        Client().get("/books/1/")  # loads the middleware once, in this thread
        threads = [
            threading.Thread(target=get, args=(path,))
            for path in ("/books/", "/books/three/", "/books/2/")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert errors == []
    counts = {r.path: r.statement_count for r in reports}
    assert counts == {"/books/1/": 2, "/books/": 19, "/books/three/": 3, "/books/2/": 2}


# --- the panel and the page report ----------------------------------------------


def test_panel(plugin: str, client: Any) -> None:
    with enabled(panel=True):
        client.get("/books/")
        refused = client.get("/_queryguard/requests.json", HTTP_HOST="example.com")
        remote = client.get(
            "/_queryguard/requests.json", REMOTE_ADDR="10.0.0.1", HTTP_HOST="localhost"
        )
        response = client.get("/_queryguard/requests.json", HTTP_HOST="localhost")
        page = client.get("/_queryguard/", HTTP_HOST="localhost")
    assert refused.status_code == 403
    assert remote.status_code == 403
    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    data = json.loads(response.content)
    assert data["watched_django"] is True
    assert [r["path"] for r in data["requests"]] == ["/books/"]
    assert data["requests"][0]["findings"]
    assert page.status_code == 200
    assert b"/_queryguard/requests.json" in page.content


def test_panel_token(client: Any) -> None:
    token = "a-panel-token-of-some-length"
    with enabled(panel=True, panel_loopback_only=False, panel_token=token):
        client.get("/books/1/")
        missing = client.get("/_queryguard/requests.json")
        sent = client.get(
            "/_queryguard/requests.json", HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        posted = client.post("/_queryguard/requests.json")
    assert missing.status_code == 401
    assert missing["WWW-Authenticate"] == "Bearer"
    assert sent.status_code == 200
    assert posted.status_code == 405


@pytest.mark.parametrize("mode", ["footer", "console"])
def test_page_report(plugin: str, client: Any, mode: str) -> None:
    with enabled(page_report=mode):
        response = client.get("/books/later/")
        clean = client.get("/books/1/")  # JSON: never changed
    assert b"queryguard" in response.content
    assert b"Book.author" in response.content
    if response.has_header("Content-Length"):
        assert int(response["Content-Length"]) == len(response.content)
    assert b"queryguard" not in clean.content


# --- track() outside requests ---------------------------------------------------


def test_track_measures_django_code(plugin: str) -> None:
    qg_django.watch()
    with track("export", report=[]) as report:
        titles = [f"{b.title} by {b.author.name}" for b in Book.objects.all()]
    assert len(titles) == 18
    assert report.statement_count == 19
    assert (REL, "Book.author") in _kinds(report)


def test_track_without_watch_sees_nothing_of_django(plugin: str) -> None:
    with track("export", report=[]) as report:
        list(Book.objects.all())
    assert report.statement_count == 0


def test_track_in_a_thread_of_its_own() -> None:
    """A worker thread: its own connection, made after watch()."""
    qg_django.watch()
    reports: list[RequestReport] = []

    def job() -> None:
        with track("job", report=reports.append, default_budget=0):
            list(Book.objects.all()[:2])

    with _without_plugin():
        thread = threading.Thread(target=job)
        thread.start()
        thread.join()
    (report,) = reports
    assert report.statement_count == 1


def test_unwatch_stops_measuring(client: Any) -> None:
    qg_django.watch()
    assert qg_django.is_watched()
    qg_django.unwatch()
    assert not qg_django.is_watched()
    with track("after", report=[]) as report:
        list(Book.objects.all())
    assert report.statement_count == 0


# --- settings ---------------------------------------------------------------


def _middleware() -> Any:
    return qg_django.QueryGuardMiddleware(lambda request: None)


def test_off_without_the_setting() -> None:
    with pytest.raises(MiddlewareNotUsed):
        _middleware()
    with (
        override_settings(QUERYGUARD_APP={"enabled": False}),
        pytest.raises(MiddlewareNotUsed),
    ):
        _middleware()
    assert not qg_django.is_watched()


def test_off_while_debug_is_false(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(qg_django, "_testing", lambda: False)  # a server
    with (
        override_settings(DEBUG=False, QUERYGUARD_APP={"enabled": True}),
        caplog.at_level(logging.ERROR),
        pytest.raises(MiddlewareNotUsed),
    ):
        _middleware()
    assert "DEBUG is False" in caplog.text
    assert not qg_django.is_watched()


def test_off_in_the_test_environment_without_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Django's test environment sets DEBUG to False: no ERROR per client."""
    assert qg_django._testing()
    with (
        override_settings(DEBUG=False, QUERYGUARD_APP={"enabled": True}),
        caplog.at_level(logging.ERROR),
        pytest.raises(MiddlewareNotUsed),
    ):
        _middleware()
    assert caplog.text == ""


def test_the_root_url_pattern_is_slash(client: Any) -> None:
    from django.urls import path

    from .library import views
    from .urls import urlpatterns

    with (
        override_settings(
            ROOT_URLCONF=type(
                "Urls", (), {"urlpatterns": [path("", views.three_books), *urlpatterns]}
            )
        ),
        enabled(budgets={"GET /": 1}) as reports,
    ):
        client.get("/")
    (report,) = reports
    assert report.route == "/"


def test_another_kind_of_response_is_left_alone(client: Any) -> None:
    from django.http import HttpResponseBase

    class Odd(HttpResponseBase):
        """A response class of a third-party library: no ``content``."""

        streaming = False

        def __iter__(self) -> Iterator[bytes]:
            return iter([b"<p>odd</p>"])

    def view(request: Any) -> HttpResponseBase:
        list(Book.objects.all())
        return Odd(content_type="text/html")

    from django.urls import path

    with (
        override_settings(
            ROOT_URLCONF=type("Urls", (), {"urlpatterns": [path("odd/", view)]})
        ),
        enabled(page_report="footer", default_budget=0) as reports,
    ):
        client.get("/odd/")
    assert _core.internal_error() is None
    assert len(reports) == 1


def test_allow_without_debug() -> None:
    config = {"enabled": True, "allow_without_debug": True}
    with override_settings(DEBUG=False, QUERYGUARD_APP=config):
        _middleware()
    assert qg_django.is_watched()


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"enabled": True, "budgets": {"GET /": -1}}, "budget"),
        ({"enabled": True, "no_such_option": 1}, "no_such_option"),
        ({"enabled": True, "panel": True, "panel_loopback_only": False}, "token"),
        ({"enabled": True, "panel": True, "panel_path": "x"}, "panel_path"),
        (["enabled"], "dictionary"),
    ],
)
def test_bad_settings(config: Any, message: str) -> None:
    with (
        override_settings(DEBUG=True, QUERYGUARD_APP=config),
        pytest.raises(ImproperlyConfigured, match=message),
    ):
        _middleware()


def test_a_token_is_never_in_the_message() -> None:
    config = {"enabled": True, "panel": True, "panel_token": "short secret"}
    with (
        override_settings(DEBUG=True, QUERYGUARD_APP=config),
        pytest.raises(ImproperlyConfigured) as raised,
    ):
        _middleware()
    assert "short secret" not in str(raised.value)


# --- errors -----------------------------------------------------------------


def test_an_internal_error_switches_the_mode_off(
    client: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from pytest_queryguard import errors

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("in-app bug")

    try:
        with _without_plugin(), enabled(panel=True):
            client.get("/books/1/")
            monkeypatch.setattr(django_backend, "_relationship_event", broken)
            with caplog.at_level(logging.ERROR):
                assert client.get("/books/1/").status_code == 200
                assert client.get("/books/1/").status_code == 200
            data = client.get("/_queryguard/requests.json", HTTP_HOST="localhost")
    finally:
        errors.reset()  # the plugin's own measurement of this test goes on
    assert isinstance(_core.internal_error(), RuntimeError)
    assert "switched off" in caplog.text
    payload = json.loads(data.content)
    assert "in-app bug" in payload["internal_error"]
    first, second = payload["requests"][::-1]  # the third was not measured
    assert first["error"] is None
    assert "in-app bug" in second["error"]
