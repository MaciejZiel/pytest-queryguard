"""The setup of the project's fixtures, measured apart (queryguard_fixtures).

Each fixture has a collector of its own while its setup runs, so one
application call in each of five fixtures is no loop. What it recorded is
checked at the end of the first test that uses the fixture and can report it,
with the fixture's name: a failure raised in the setup itself would be an
error of the test, and hide what the test does.
"""

from __future__ import annotations

import inspect
from collections.abc import Generator
from dataclasses import dataclass
from typing import Any

import pytest

from . import blocks, callsite
from .collector import QueryCollector, pop, push, restore, suspend
from .errors import record_error

MODES = ("off", "warn", "fail")


@dataclass(slots=True, eq=False)
class Setup:
    """A fixture's finished setup that recorded something to check."""

    name: str
    # the fixture, and those whose setup requested it with getfixturevalue()
    fixtures: tuple[pytest.FixtureDef[Any], ...]
    collector: QueryCollector
    # the test it was reported at: a rerun of that test reports it again
    nodeid: str | None = None


class FixtureSetups:
    """Registered as a plugin only when the option is on."""

    def __init__(
        self,
        max_events: int | None,
        in_call: pytest.StashKey[bool],
        test_code: callsite.TestCode,
    ) -> None:
        self._max_events = max_events
        self._in_call = in_call  # true in the item's stash while its body runs
        self._test_code = test_code
        # the setups that run now, innermost last; no collector: not measured
        self._running: list[tuple[pytest.FixtureDef[Any], QueryCollector | None]] = []
        self._setups: list[Setup] = []

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(
        self, fixturedef: pytest.FixtureDef[Any], request: pytest.FixtureRequest
    ) -> Generator[None, Any, Any]:
        # requested in the test's body: the test's own measurement has it
        if request._pyfuncitem.stash.get(self._in_call, False):
            return (yield)
        collector: QueryCollector | None = None
        # the setup that requested this one with getfixturevalue() waits
        outer = self._running[-1][1] if self._running else None
        index = None if outer is None else suspend(outer)
        try:
            filename = _source(fixturedef)
            if filename is not None and callsite.of_the_project(filename):
                self._test_code.add_fixture_file(filename)
                collector = QueryCollector()
                collector.max_events = self._max_events
                push(collector)
        except Exception as exc:  # noqa: BLE001  # a plugin bug must never break the user suite
            record_error(exc, "start of a fixture's measurement")
            collector = None
        self._running.append((fixturedef, collector))
        recording = blocks.record_entered(collector)
        try:
            result = yield
        finally:
            blocks.stop_recording(recording)
            self._running.pop()
            if collector is not None:
                pop(collector)
            if outer is not None and index is not None:
                restore(outer, index)
        # not reached when the setup raised: its error is reported alone
        if collector is not None and collector.statement_count:
            users = (fixturedef, *(running for running, _ in self._running))
            self._setups.append(Setup(fixturedef.argname, users, collector))
        return result

    def of(self, item: pytest.Item) -> list[Setup]:
        """The setups to report at this test: of fixtures it uses, not
        reported yet (or at this same test, which runs again)."""
        if not self._setups:
            return []
        used = _fixtures_of(item)
        return [
            setup
            for setup in self._setups
            if setup.nodeid in (None, item.nodeid)
            and any(id(fixture) in used for fixture in setup.fixtures)
        ]

    def reported(self, setup: Setup, item: pytest.Item, *, clean: bool) -> None:
        if clean:  # nothing to say at a rerun either: let its events go
            self._setups.remove(setup)
        else:
            setup.nodeid = item.nodeid

    @pytest.hookimpl
    def pytest_fixture_post_finalizer(self, fixturedef: pytest.FixtureDef[Any]) -> None:
        self._setups = [s for s in self._setups if s.fixtures[0] is not fixturedef]


def _fixtures_of(item: pytest.Item) -> set[int]:
    """The ids of the fixtures the test uses, also through other fixtures."""
    used: set[int] = set()
    info = getattr(item, "_fixtureinfo", None)
    if info is not None:
        for fixturedefs in info.name2fixturedefs.values():
            used.update(map(id, fixturedefs))
    # and those requested by name while it ran
    request = getattr(item, "_request", None)
    used.update(map(id, getattr(request, "_fixture_defs", {}).values()))
    return used


def _source(fixturedef: pytest.FixtureDef[Any]) -> str | None:
    """The file of the fixture's function; None for a callable without one."""
    code = getattr(inspect.unwrap(fixturedef.func), "__code__", None)
    return None if code is None else code.co_filename
