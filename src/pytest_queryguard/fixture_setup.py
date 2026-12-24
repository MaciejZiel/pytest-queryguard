"""The setup of the project's fixtures, measured apart (queryguard_fixtures).

Each fixture has a collector of its own while its setup runs, so one
application call in each of five fixtures is no loop. What it recorded is
checked at the end of the test that set the fixture up, and reported there
with the fixture's name: a failure raised in the setup itself would be an
error of the test, and hide what the test does.
"""

from __future__ import annotations

import inspect
from collections.abc import Generator
from dataclasses import dataclass
from typing import Any

import pytest

from . import blocks
from .callsite import in_installed_package
from .collector import QueryCollector, pop, push
from .errors import record_error

MODES = ("off", "warn", "fail")


@dataclass(frozen=True, slots=True)
class Setup:
    """A fixture's finished setup that recorded something to check."""

    name: str
    nodeid: str
    # set up for the one test, or shared with the tests that come after
    shared: bool
    collector: QueryCollector


class FixtureSetups:
    """Registered as a plugin only when the option is on."""

    def __init__(self, max_events: int | None, in_call: pytest.StashKey[bool]) -> None:
        self._max_events = max_events
        self._in_call = in_call  # true in the item's stash while its body runs
        self._measuring = False
        self._setups: list[Setup] = []

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(
        self, fixturedef: pytest.FixtureDef[Any], request: pytest.FixtureRequest
    ) -> Generator[None, Any, Any]:
        item = request._pyfuncitem
        # requested in the test body, or by a fixture with getfixturevalue():
        # the measurement that runs has it
        if (
            self._measuring
            or item.stash.get(self._in_call, False)
            or not _of_the_project(fixturedef)
        ):
            return (yield)
        collector = QueryCollector()
        collector.max_events = self._max_events
        try:
            push(collector)
        except Exception as exc:  # noqa: BLE001  # a plugin bug must never break the user suite
            record_error(exc, "start of a fixture's measurement")
            return (yield)
        self._measuring = True
        recording = blocks.record_entered(collector)
        try:
            result = yield
        finally:
            self._measuring = False
            blocks.stop_recording(recording)
            pop(collector)
        # not reached when the setup raised: its error is reported alone
        if collector.statement_count:
            self._setups.append(
                Setup(
                    fixturedef.argname,
                    item.nodeid,
                    fixturedef.scope != "function",
                    collector,
                )
            )
        return result

    def take(self, nodeid: str, *, exempt: bool) -> list[Setup]:
        """The setups to report at this test, each only once.

        A shared fixture is left for the next test when this one cannot
        report it (``exempt``); so is one whose first test failed on its own
        or was skipped, as this is not called then.
        """
        taken = [s for s in self._setups if not (exempt and s.shared)]
        self._setups = [s for s in self._setups if exempt and s.shared]
        return [s for s in taken if s.shared or s.nodeid == nodeid]

    @pytest.hookimpl(trylast=True)
    def pytest_runtest_teardown(self, item: pytest.Item) -> None:
        self._setups = [s for s in self._setups if s.shared]


def _of_the_project(fixturedef: pytest.FixtureDef[Any]) -> bool:
    """Whether the fixture's function is not an installed package's (or pytest's)."""
    try:
        func: Any = inspect.unwrap(fixturedef.func)
        code = getattr(func, "__code__", None)
        return code is not None and not in_installed_package(code.co_filename)
    except Exception:  # noqa: BLE001  # an odd callable: leave it alone
        return False
