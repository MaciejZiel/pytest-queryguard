"""Sync database calls inside a running event loop (SQLAlchemy only).

``async def endpoint(): session.execute(...)`` with a plain ``Session`` runs
the statement on the event loop's own thread: every other request that loop
serves waits for the database. The code works and the tests pass, so nothing
shows it. This check marks each statement that runs while an asyncio event
loop is running in the current thread on an engine with a sync driver, in
async code of the application or in an ASGI request.

The engine's dialect tells the two apart. ``AsyncSession`` and
``AsyncEngine`` run on an async driver (asyncpg, aiosqlite, ...) through
SQLAlchemy's bridge: the ORM runs in a greenlet and the driver is awaited,
so the loop goes on, and nothing is reported. A sync driver (psycopg2,
sqlite3, ...) blocks the thread wherever it is called from, also inside
``AsyncSession.run_sync()``. A statement run in a worker thread
(``asyncio.to_thread``, ``run_in_threadpool``, a plain ``def`` FastAPI
endpoint) is not reported either: that thread has no running loop.

The stack tells the rest (``callsite.find_loop_site``): a statement of an
ASGI ``lifespan`` (the application's startup and shutdown) serves no request
yet, and one that an async test runs through a sync function of the
application, with no ``async def`` of the application or request between
them, blocks only the test's own loop: neither is reported. Statements of
test code are left out too: an async test that sets up data with a sync
session blocks no one.

A finding names the ``async def`` of the application nearest to the
statements (the endpoint, middleware or dependency to change), else their
first application frame; a statement that no line of the application ran
(a lazy load while FastAPI serialized the response of an ``async def``
endpoint) is named after the endpoint of the request it ran in.

Django is not checked: its ORM raises ``SynchronousOnlyOperation`` in async
code by itself.
"""

from __future__ import annotations

from asyncio import _get_running_loop
from pathlib import Path
from typing import Any

from . import blocks, collector, listeners
from .callsite import find_loop_site
from .events import CallSite, LoopSite, StatementEvent
from .findings import KIND_SYNC_IN_ASYNC, Finding

_enabled = 0
# the label of a finding whose call site is unknown
UNKNOWN = "<unknown>"
_FIX = (
    "  fix: use AsyncSession / create_async_engine, or run the sync work in a\n"
    "       thread (await run_in_threadpool(...) / asyncio.to_thread(...)),\n"
    "       or make the endpoint a plain def"
)


def _blocks_loop(conn: Any) -> bool:
    """True when a statement of ``conn`` run now blocks a running event loop:
    one runs in this thread and the engine's driver is sync."""
    if _get_running_loop() is None:
        return False
    try:
        return not conn.dialect.is_async
    except Exception:  # noqa: BLE001  # a plugin bug must never break the user suite
        return False


def _check(conn: Any) -> LoopSite | None:
    """Where a statement of ``conn`` run now blocks a running event loop
    that serves the application, else None (see the module's docstring).

    Called by the cursor listener (``listeners.sync_in_async_check``) for
    each statement while the check is on.
    """
    if not _blocks_loop(conn):
        return None
    return find_loop_site()


def _blocking(conn: Any) -> bool:
    """True when a statement of ``conn`` run now is reported: ``_check``
    for a caller that records no LoopSite, such as an in-application
    listener that only sets ``StatementEvent.blocking`` (the finding then
    names the statement's call site)."""
    return _blocks_loop(conn) and find_loop_site() is not None


def enable() -> None:
    """Turn the check on in the plugin's cursor listener; calls nest, see
    ``disable()``."""
    global _enabled
    _enabled += 1
    if _enabled == 1:
        listeners.sync_in_async_check = _check


def disable() -> None:
    global _enabled
    if _enabled == 0:
        return
    _enabled -= 1
    if _enabled == 0:
        listeners.sync_in_async_check = None


def label(site: CallSite | None) -> str:
    """The function the statements ran in: the identity has its file."""
    return UNKNOWN if site is None else site.function


def _sites(stmt: StatementEvent) -> tuple[CallSite | None, CallSite | None]:
    """(the statement's first application frame, the function it is
    reported under): see LoopSite. Without one, the call site is both."""
    loop = stmt.loop_site
    if loop is None:
        return stmt.callsite, stmt.callsite
    return loop.site, loop.function if loop.function is not None else loop.site


def _function_line(loop: LoopSite | None, cwd: Path | None) -> list[str]:
    """The line that names the async function or the request of a finding,
    when the ``first at`` line does not."""
    from .messages import _display_path

    if loop is None or loop.function is None:
        return []
    function, site = loop.function, loop.site
    where = f"{function.function} ({_display_path(function.filename, cwd)}:{function.lineno})"
    if loop.endpoint:
        return [f"  in a request to {where}"]
    if site is not None and (site.filename, site.function) == (
        function.filename,
        function.function,
    ):
        return []
    return [f"  in async function {where}"]


def findings(
    c: collector.QueryCollector,
    *,
    cwd: Path | None = None,
    sieve: blocks.Sieve | None = None,
) -> list[Finding]:
    """One finding per async function of the application that blocked the
    loop (see the module's docstring).

    With a ``sieve``, one whose statements all ran inside ``ignore()`` blocks
    for the kind is left out.
    """
    from .messages import _display_path, _first_at, _stack, docs_line, kind_line

    if c.blocking_count > len(c.blocking):
        sieve = None  # unstored events may have run outside the blocks

    grouped: dict[tuple[str, str] | None, list[StatementEvent]] = {}
    for stmt in c.blocking:
        if stmt.test_code:
            continue
        where = _sites(stmt)[1]
        key = None if where is None else (where.filename, where.function)
        grouped.setdefault(key, []).append(stmt)
    result = []
    for stmts in grouped.values():
        first = stmts[0]
        site, where = _sites(first)
        name = label(where)
        if sieve is not None and sieve.drops(stmts, KIND_SYNC_IN_ASYNC, name):
            continue
        stack = _stack(site, cwd)
        count = len(stmts)
        ran = "1 statement" if count == 1 else f"{count} statements"
        message = "\n".join(
            [
                f"  {ran} ran on a sync Session inside a running event loop",
                "  (blocking it: the loop serves nothing else meanwhile)",
                *_first_at(site, stack, cwd),
                *_function_line(first.loop_site, cwd),
                kind_line(KIND_SYNC_IN_ASYNC, name),
                docs_line(KIND_SYNC_IN_ASYNC),
                _FIX,
            ]
        )
        result.append(
            Finding(
                kind=KIND_SYNC_IN_ASYNC,
                label=name,
                file=None if where is None else _display_path(where.filename, cwd),
                function=None if where is None else where.function,
                message=message,
                line=None if where is None else where.lineno,
                count=count,
                stack=stack,
            )
        )
    return result
