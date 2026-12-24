"""Leave the set-up and tear-down of a unittest test out of its measurement.

unittest runs ``setUp()``, the test method, ``tearDown()`` and the cleanups
in one call, and both the plugin's call phase and the Django runner's
``startTest()`` measure that whole call. The set-up and tear-down of a pytest
fixture are never measured, and work moved from a fixture into ``setUp()``
(or the other way) should not change what a test reports, so
``SetUpPause.install()`` wraps the set-up and tear-down methods of one test
case: each runs with the test's collector off the stack
(``collector.suspend()``; the measurement starts anew after ``setUp()`` and
keeps its start in the tear-down, so the objects loaded before keep their
origin), the route budgets and the
``queryguard`` fixture's counts paused too, and the trackers of the
experimental checks tracking no new loads. Reads still count for those
checks: a relationship or a column that only ``tearDown()`` reads is read,
as it was when the whole call was measured.

The wrappers are attributes of the instance (unittest and pytest make a new
instance per test), so the class is untouched, and ``end()`` takes them off
again. ``doCleanups()`` runs every cleanup, also those the test method added
itself; the ``asyncSetUp()`` and ``asyncTearDown()`` of
``IsolatedAsyncioTestCase`` are wrapped as coroutines. ``setUpClass()`` and
Django's ``setUpTestData()`` run before the measurement starts, as before.

``queryguard_measure_unittest_setup = true`` (``settings.QUERYGUARD
["measure_unittest_setup"]`` for the Django runner) measures the whole call
again, as up to 1.4.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any

from . import collector as collectors
from .errors import record_error

# unittest (and pytest, for a unittest test) leaves the frames of a module
# with this global out of a failure's traceback: an error raised in setUp()
# shows no frame of the wrapper around it.
__unittest = True

# The methods unittest looks up on the test case to set it up and tear it
# down: ``TestCase.run()`` calls ``self.setUp()``, ``self.tearDown()`` and
# ``self.doCleanups()``, and ``IsolatedAsyncioTestCase`` also
# ``self.asyncSetUp()`` and ``self.asyncTearDown()``.
SET_UP = ("setUp", "asyncSetUp")
PHASES = (*SET_UP, "tearDown", "asyncTearDown", "doCleanups")

_MISSING = object()


def _nothing() -> None:
    pass


class SetUpPause:
    """The measurement of one unittest test, paused while it sets up and tears down.

    ``stop`` and ``restart`` pause and resume what records beside the
    collector (the trackers of the experimental checks, the route budgets).
    """

    def __init__(
        self,
        collector: collectors.QueryCollector,
        stop: Callable[[], None] = _nothing,
        restart: Callable[[], None] = _nothing,
    ) -> None:
        self.collector = collector
        self.stop = stop
        self.restart = restart
        self.paused = False
        self.ended = False
        self.phase = ""  # the method that runs while paused
        self.done = False  # whether that method returned, when restart() runs
        self._index = 0  # where the collector was on the stack
        # name -> (the wrapper, what the instance held under the name before)
        self._wrapped: dict[str, tuple[object, object]] = {}
        self._test: Any = None

    def install(self, test: Any) -> None:
        """Wrap the set-up and tear-down methods of ``test``, on the instance."""
        own = vars(test)
        self._test = test  # first: end() takes off what an error left
        for name in PHASES:
            method = getattr(test, name, None)
            if method is None or not callable(method):
                continue
            wrapper = self._wrap(name, method)
            self._wrapped[name] = (wrapper, own.get(name, _MISSING))
            own[name] = wrapper

    def _wrap(self, name: str, method: Callable[..., Any]) -> Callable[..., Any]:
        pause, resume = self.pause, self.resume
        if inspect.iscoroutinefunction(method):

            @functools.wraps(method)
            async def phase_async(*args: Any, **kwargs: Any) -> Any:
                paused = pause(name)
                done = False
                try:
                    result = await method(*args, **kwargs)
                    done = True
                    return result
                finally:
                    if paused:
                        resume(done)

            return phase_async

        @functools.wraps(method)
        def phase(*args: Any, **kwargs: Any) -> Any:
            # False when already paused (a tearDown() that calls doCleanups())
            # or after the measurement ended (pytest --pdb runs tearDown() in
            # the teardown phase)
            paused = pause(name)
            done = False
            try:
                result = method(*args, **kwargs)
                done = True
                return result
            finally:
                if paused:
                    resume(done)

        return phase

    def pause(self, phase: str = "") -> bool:
        """Stop recording; True when this call paused, so that it resumes."""
        if self.paused or self.ended:
            return False
        try:
            index = collectors.suspend(self.collector)
            if index is None:
                return False
            self._index = index
            self.paused = True
            self.phase = phase
            self.stop()
        except Exception as exc:  # noqa: BLE001  # a plugin bug must never break the user suite
            record_error(exc, "unittest set-up and tear-down")
        return self.paused

    def resume(self, done: bool = True) -> None:
        if not self.paused:
            return
        self.paused = False
        self.done = done
        if self.ended:
            return  # the measurement ended inside (the Django runner's cleanup)
        try:
            try:
                self.restart()
            finally:
                # last: the collectors stop() took off come back first
                collectors.restore(self.collector, self._index)
            if self.phase in SET_UP and not self.collector.statement_count:
                # the objects setUp() loaded were loaded before the test, as a
                # fixture's: no origin here, also when something else that
                # measures (queryguard_fixtures) gave them one
                self.collector.since = collectors.generation()
        except Exception as exc:  # noqa: BLE001  # a plugin bug must never break the user suite
            record_error(exc, "unittest set-up and tear-down")

    def end(self) -> None:
        """The measurement ends: nothing resumes from now on, and the test
        case gets its own methods back (unless something replaced ours)."""
        self.ended = True
        test, self._test = self._test, None
        if test is None:
            return
        own = vars(test)
        for name, (wrapper, before) in self._wrapped.items():
            if own.get(name) is not wrapper:
                continue  # replaced since: pytest --pdb defers tearDown()
            if before is _MISSING:
                del own[name]
            else:
                own[name] = before
        self._wrapped.clear()
