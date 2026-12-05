"""Sync database calls inside a running event loop (SQLAlchemy only).

``async def endpoint(): session.execute(...)`` with a plain ``Session`` runs
the statement on the event loop's own thread: every other request that loop
serves waits for the database. The code works and the tests pass, so nothing
shows it. This check marks each statement that runs while an asyncio event
loop is running in the current thread on an engine with a sync driver.

The engine's dialect tells the two apart. ``AsyncSession`` and
``AsyncEngine`` run on an async driver (asyncpg, aiosqlite, ...) through
SQLAlchemy's bridge: the ORM runs in a greenlet and the driver is awaited,
so the loop goes on, and nothing is reported. A sync driver (psycopg2,
sqlite3, ...) blocks the thread wherever it is called from, also inside
``AsyncSession.run_sync()``. A statement run in a worker thread
(``asyncio.to_thread``, ``run_in_threadpool``, a plain ``def`` FastAPI
endpoint) is not reported either: that thread has no running loop.
Statements of test code are left out: an async test that sets up data with a
sync session blocks no one.

Django is not checked: its ORM raises ``SynchronousOnlyOperation`` in async
code by itself.
"""

from __future__ import annotations

from asyncio import _get_running_loop
from pathlib import Path
from typing import Any

from . import blocks, collector, listeners
from .events import CallSite, StatementEvent
from .findings import KIND_SYNC_IN_ASYNC, Finding

_enabled = 0
# the label of a finding whose call site is unknown
UNKNOWN = "<unknown>"
_FIX = (
    "  fix: use AsyncSession / create_async_engine, or run the sync work in a\n"
    "       thread (await run_in_threadpool(...) / asyncio.to_thread(...)),\n"
    "       or make the endpoint a plain def"
)


def _blocking(conn: Any) -> bool:
    """True when a statement of ``conn`` run now blocks a running event loop.

    Called by the cursor listener (``listeners.sync_in_async_check``) for
    each statement while the check is on, and by the in-app listener for
    each statement of a unit whose settings have ``sync_in_async="on"``.
    """
    if _get_running_loop() is None:
        return False
    try:
        return not conn.dialect.is_async
    except Exception:  # noqa: BLE001  # a plugin bug must never break the user suite
        return False


def enable() -> None:
    """Turn the check on in the plugin's cursor listener; calls nest, see
    ``disable()``."""
    global _enabled
    _enabled += 1
    if _enabled == 1:
        listeners.sync_in_async_check = _blocking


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


def findings(
    c: collector.QueryCollector,
    *,
    cwd: Path | None = None,
    sieve: blocks.Sieve | None = None,
) -> list[Finding]:
    """One finding per function of the application that blocked the loop.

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
        site = stmt.callsite
        key = None if site is None else (site.filename, site.function)
        grouped.setdefault(key, []).append(stmt)
    result = []
    for stmts in grouped.values():
        first = stmts[0]
        site = first.callsite
        name = label(site)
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
                kind_line(KIND_SYNC_IN_ASYNC, name),
                docs_line(KIND_SYNC_IN_ASYNC),
                _FIX,
            ]
        )
        result.append(
            Finding(
                kind=KIND_SYNC_IN_ASYNC,
                label=name,
                file=None if site is None else _display_path(site.filename, cwd),
                function=None if site is None else site.function,
                message=message,
                line=None if site is None else site.lineno,
                count=count,
                stack=stack,
            )
        )
    return result
