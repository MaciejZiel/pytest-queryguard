"""The in-app mode for Django: a middleware, and the ORM hook for ``track()``.

Put the middleware first in ``MIDDLEWARE`` and turn it on in the settings::

    MIDDLEWARE = [
        "pytest_queryguard.app.django.QueryGuardMiddleware",
        ...
    ]
    QUERYGUARD_APP = {"enabled": DEBUG, "budgets": {"GET /books/*": 10}}

The keys of ``QUERYGUARD_APP`` are the fields of ``Settings`` and the panel
options of ``QueryGuardWSGI``, plus ``enabled`` and ``allow_without_debug``.
Without ``enabled`` Django drops the middleware (``MiddlewareNotUsed``), and
so it does, with an error logged, while ``DEBUG`` is False unless
``allow_without_debug`` is set.

Statements and lazy loads come from the Django integration of the pytest
plugin (``django_backend``): its execute wrapper and patches feed the
collector of the in-app unit running in the current context, as they feed
a test's. Outside HTTP, ``watch()`` once at startup and ``track()`` measure
Django code (a Celery task, a management command). See docs/in-app.md.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from typing import Any
from urllib.parse import quote

from asgiref.sync import iscoroutinefunction, markcoroutinefunction
from django.conf import settings as django_settings
from django.core.exceptions import ImproperlyConfigured, MiddlewareNotUsed
from django.http import HttpRequest, HttpResponse, HttpResponseBase

from .. import django_backend
from . import _core, _page, _panel
from ._core import Active, RequestReport, Settings, Tracker
from ._wsgi import _log_raised

__all__ = ["QueryGuardMiddleware", "is_watched", "unwatch", "watch"]

SETTING = "QUERYGUARD_APP"
_PANEL_OPTIONS = (
    "panel",
    "panel_path",
    "panel_history",
    "panel_loopback_only",
    "panel_token",
)


def _live() -> Active | None:
    """The in-app unit of this context for ``django_backend``; None when off."""
    if _core._error is not None:
        return None
    return _core.live()


def watch() -> None:
    """Measure Django's ORM in requests and ``track()`` units; idempotent.

    The middleware calls it; call it yourself for ``track()`` without the
    middleware: in ``AppConfig.ready()``, or when a worker or command starts.
    Covers every database alias. Raises ``RuntimeError`` before
    ``django.setup()`` has loaded the models.
    """
    try:
        ready = django_backend.watch_app(_live, _core.fail)
    except Exception as exc:  # noqa: BLE001  # never break the application
        _core.fail(exc, "watch()")
        return
    if not ready:
        raise RuntimeError(
            "queryguard: watch() needs Django's models loaded; call it from "
            "AppConfig.ready() or after django.setup()"
        )


def unwatch() -> None:
    """Stop measuring Django; units that run on see no Django statements."""
    django_backend.unwatch_app()


def is_watched() -> bool:
    """True while ``watch()`` (or the middleware) measures Django."""
    return django_backend._app_live is not None


def _options() -> dict[str, Any]:
    """``QUERYGUARD_APP`` without the keys of the middleware itself.

    Raises ``MiddlewareNotUsed`` when the middleware is off and
    ``ImproperlyConfigured`` for a malformed value.
    """
    raw = getattr(django_settings, SETTING, None)
    if raw is None:
        raise MiddlewareNotUsed(f"{SETTING} is not set")
    if not isinstance(raw, Mapping):
        raise ImproperlyConfigured(
            f"{SETTING} must be a dictionary, got {type(raw).__name__}"
        )
    options = dict(raw)
    enabled = options.pop("enabled", False)
    allow_without_debug = options.pop("allow_without_debug", False)
    if not enabled:
        raise MiddlewareNotUsed(f"{SETTING}['enabled'] is not set")
    if not django_settings.DEBUG and not allow_without_debug:
        if _testing():
            # Django's test environment sets DEBUG to False; the plugin
            # measures the tests themselves.
            raise MiddlewareNotUsed("DEBUG is False in Django's test environment")
        _core.logger.error(
            "queryguard: %s['enabled'] is set but DEBUG is False; the in-app "
            "middleware stays off. It is a development aid: never enable it in "
            "production. For a staging server, also set "
            "%s['allow_without_debug'] = True.",
            SETTING,
            SETTING,
        )
        raise MiddlewareNotUsed("DEBUG is False")
    return options


def _testing() -> bool:
    """Whether Django's test environment is set up (setup_test_environment()
    keeps the settings it changed, DEBUG among them, in saved_data)."""
    utils = sys.modules.get("django.test.utils")
    state = getattr(utils, "_TestState", None)
    return getattr(state, "saved_data", None) is not None


class QueryGuardMiddleware:
    """Run the N+1 rules and budgets on every request of a Django project.

    Configured by the ``QUERYGUARD_APP`` setting (see the module). Each
    request is one unit, from this middleware to the end of the response
    (the last part of a streamed body); put it first in ``MIDDLEWARE`` so
    that the statements of the other middleware count too. Budgets match
    the route (``/books/<int:pk>/``) and the path. Sync and async: under
    ASGI the async views and the sync code Django runs for them in threads
    are one unit.
    """

    sync_capable = True
    async_capable = True

    def __init__(self, get_response: Callable[[HttpRequest], Any]) -> None:
        options = _options()
        panel = {name: options.pop(name) for name in _PANEL_OPTIONS if name in options}
        try:
            self.settings = Settings(**options)
            self.panel = bool(panel.get("panel", False))
            self.panel_path = _panel.normalize_path(
                panel.get("panel_path", "/_queryguard")
            )
            self.panel_loopback_only = panel.get("panel_loopback_only", True)
            self._panel_token = _panel.check_token(
                panel.get("panel_token"), self.panel, self.panel_loopback_only
            )
            self.history = (
                _panel.History(panel.get("panel_history", 50)) if self.panel else None
            )
        except (TypeError, ValueError) as exc:
            # The value of a key may be a secret (panel_token): only the message.
            raise ImproperlyConfigured(f"{SETTING}: {exc}") from None
        self.get_response = get_response
        self.is_async = iscoroutinefunction(get_response)
        if self.is_async:
            markcoroutinefunction(self)
        watch()

    def __call__(self, request: HttpRequest) -> Any:
        if self.is_async:
            return self.__acall__(request)
        served = self._panel_response(request)
        if served is not None:
            return served
        tracker = _start(self.settings, request)
        if tracker is None:
            return self.get_response(request)
        try:
            response = self.get_response(request)
        except BaseException:
            self._abort(tracker, request)
            raise
        return self._respond(tracker, request, response)

    async def __acall__(self, request: HttpRequest) -> Any:
        served = self._panel_response(request)
        if served is not None:
            return served
        tracker = _start(self.settings, request)
        if tracker is None:
            return await self.get_response(request)
        try:
            response = await self.get_response(request)
        except BaseException:
            self._abort(tracker, request)
            raise
        return self._respond(tracker, request, response)

    @property
    def reports(self) -> tuple[RequestReport, ...]:
        """The reports the panel holds, oldest first; empty without the panel."""
        return self.history.snapshot() if self.history is not None else ()

    # --- the end of a request ----------------------------------------------

    def _abort(self, tracker: Tracker, request: HttpRequest) -> None:
        """An exception left the rest of the chain: the server answers 500."""
        tracker.detach()
        tracker.report.status = 500
        self._finish(tracker, request)

    def _respond(
        self, tracker: Tracker, request: HttpRequest, response: HttpResponseBase
    ) -> HttpResponseBase:
        tracker.detach()
        try:
            tracker.report.status = int(response.status_code)
        except (TypeError, ValueError, AttributeError):
            pass
        if getattr(response, "streaming", False) and _wrap_stream(
            response, tracker, self, request
        ):
            return response  # ends with the last part of the body
        if self.settings.page_report != "off" and not getattr(
            response, "streaming", False
        ):
            self._page_report(tracker, request, response)
        self._finish(tracker, request)
        warning, tracker.warning = tracker.warning, None
        if warning is not None:
            # "warn" under an "error" filter, and the view itself succeeded:
            # Django answers it as any exception of a middleware.
            raise warning
        return response

    def _finish(self, tracker: Tracker, request: HttpRequest) -> None:
        if tracker.finished:
            return
        report = tracker.finish(
            _route(request) if tracker.report.route is None else None
        )
        if self.history is not None:
            self.history.add(report)

    def _page_report(
        self, tracker: Tracker, request: HttpRequest, response: HttpResponseBase
    ) -> None:
        """Add the findings to an HTML response, as the other middleware do."""
        try:
            if not isinstance(response, HttpResponse):
                return  # another kind of response: left as it is
            body = response.content
            headers = list(response.items())
            if not response.has_header("Content-Length"):
                # The body is complete: its length is known, as declared.
                headers.append(("Content-Length", str(len(body))))
            limit = _page.eligible(response.status_code, headers, request.method)
            if limit is None or limit != len(body):
                return
            report = tracker.preview(_route(request))
            if report is None:
                return
            new_body = _page.inject(
                body, report, self.settings.page_report, list(response.items())
            )
            if new_body is None:
                return
            response.content = new_body
            if response.has_header("Content-Length"):
                response["Content-Length"] = str(len(new_body))
            # ETag and digests described the original bytes
            for name in [n for n, _ in response.items()]:
                if name.lower() in _page.STALE_HEADERS:
                    del response[name]
        except Exception as exc:  # noqa: BLE001  # never break the application
            _core.fail(exc, "the page report")

    # --- the panel -----------------------------------------------------------

    def _panel_response(self, request: HttpRequest) -> HttpResponse | None:
        if self.history is None:
            return None
        target = _panel.route(self.panel_path, request.path_info)
        if target is None:
            return None
        meta = request.META
        method = request.method
        if method not in ("GET", "HEAD"):
            status, body, kind = 405, b"method not allowed", "text/plain"
        elif not _panel.allowed(
            meta.get("REMOTE_ADDR") or None,
            self.panel_loopback_only,
            meta.get("HTTP_HOST"),
        ):
            status, body, kind = (
                403,
                b"the panel answers loopback clients only",
                "text/plain",
            )
        elif target == "json" and not _panel.authorized(
            self._panel_token, meta.get("HTTP_AUTHORIZATION")
        ):
            status, body, kind = 401, _panel.UNAUTHORIZED, "text/plain"
        elif target == "html":
            # The script prefix (a project served under a path), as Django adds it.
            path = request.path
            root = path[: len(path) - len(request.path_info)].rstrip("/")
            json_url = quote(f"{root}{self.panel_path}/requests.json", safe="/")
            status, body, kind = 200, _panel.html_body(json_url), "text/html"
        elif target == "json":
            assert self.history is not None
            status, body, kind = 200, _panel.json_body(self.history), "application/json"
        else:
            status, body, kind = 404, b"not found", "text/plain"
        response = HttpResponse(
            b"" if method == "HEAD" else body,
            status=status,
            content_type=f"{kind}; charset=utf-8",
        )
        response["Content-Length"] = str(len(body))
        for name, value in _panel.HEADERS:
            response[name] = value
        if status == 401:
            response[_panel.CHALLENGE[0]] = _panel.CHALLENGE[1]
        return response


# --- streamed responses -----------------------------------------------------


class _Body:
    """A streamed body made in its request's unit; the unit ends with it.

    Django closes the original iterator itself (it registered its
    ``close()``); ``close()`` here only ends the unit, for a body the server
    did not read to its end.
    """

    def __init__(
        self,
        parts: Any,
        tracker: Tracker,
        owner: QueryGuardMiddleware,
        request: HttpRequest,
    ) -> None:
        self._parts = parts
        self._tracker = tracker
        self._owner = owner
        self._request = request
        self._failed = False

    def close(self) -> None:
        self._end()

    def _end(self) -> None:
        tracker = self._tracker
        if tracker.finished:
            return
        self._owner._finish(tracker, self._request)
        warning, tracker.warning = tracker.warning, None
        if warning is not None and not self._failed:
            # The response has started: log it, as the WSGI middleware does.
            _log_raised(warning)


class _SyncBody(_Body):
    def __iter__(self) -> Iterator[Any]:
        return self

    def __next__(self) -> Any:
        token = _core.current.set(self._tracker.active)
        try:
            return next(self._parts)
        except StopIteration:
            self._end()
            raise
        except BaseException:
            self._failed = True
            self._end()
            raise
        finally:
            _core.current.reset(token)


class _AsyncBody(_Body):
    """No ``__iter__``: Django tells an async body by its absence."""

    def __aiter__(self) -> AsyncIterator[Any]:
        return self

    async def __anext__(self) -> Any:
        token = _core.current.set(self._tracker.active)
        try:
            return await self._parts.__anext__()
        except StopAsyncIteration:
            self._end()
            raise
        except BaseException:
            self._failed = True
            self._end()
            raise
        finally:
            _core.current.reset(token)

    async def aclose(self) -> None:
        try:
            close = getattr(self._parts, "aclose", None)
            if close is not None:
                await close()
        finally:
            self._end()


def _wrap_stream(
    response: Any,
    tracker: Tracker,
    owner: QueryGuardMiddleware,
    request: HttpRequest,
) -> bool:
    """Make ``response``'s body in the request's unit; False when not wrapped.

    A ``FileResponse`` too: its file may read the database. It is then sent
    as any streamed body, not by the server's ``wsgi.file_wrapper``.
    """
    try:
        kind = _AsyncBody if getattr(response, "is_async", False) else _SyncBody
        parts = response.streaming_content
        if kind is _SyncBody:
            parts = iter(parts)
        response.streaming_content = kind(parts, tracker, owner, request)
    except Exception as exc:  # noqa: BLE001  # never break the application
        _core.fail(exc, "a streamed response")
        return False
    return True


# --- helpers ---------------------------------------------------------------


def _route(request: HttpRequest) -> str | None:
    """The URL pattern the request matched (``/books/<int:pk>/``), or None."""
    match = getattr(request, "resolver_match", None)
    route = getattr(match, "route", None)
    if not isinstance(route, str):
        return None
    if not route:
        return "/" if match is not None else None  # path("", view)
    return route if route.startswith("^") else "/" + route


def _start(settings: Settings, request: HttpRequest) -> Tracker | None:
    """A started tracker for the request; None when the mode is off or not sampled."""
    if _core._error is not None or not _core.sampled(settings):
        return None
    try:
        method = request.method
        path = request.path_info
        tracker = Tracker(settings, f"{method} {path}", method=method, path=path)
        tracker.start()
        return tracker
    except Exception as exc:  # noqa: BLE001  # never break the application
        _core.fail(exc, "the start of a request")
        return None
