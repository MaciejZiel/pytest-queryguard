from __future__ import annotations

import inspect
import sys
from collections.abc import Iterator

import pytest

from pytest_queryguard.callsite import find_callsite
from pytest_queryguard.events import CallSite


def test_callsite_points_to_test_file() -> None:
    site = find_callsite()
    expected = inspect.currentframe().f_lineno - 1  # type: ignore[union-attr]
    assert site is not None
    assert site.filename.endswith("test_callsite.py")
    assert site.lineno == expected
    assert site.function == "test_callsite_points_to_test_file"


def test_callsite_skips_stdlib_frames() -> None:
    import functools

    holder: list[object] = []
    functools.partial(lambda: holder.append(find_callsite()))()
    site = holder[0]
    assert site is not None
    assert site.filename.endswith("test_callsite.py")  # type: ignore[attr-defined]


def test_stdlib_files_are_internal() -> None:
    import json

    from pytest_queryguard.callsite import _is_internal

    assert _is_internal(json.__file__)


def test_callsite_found_through_parent_greenlet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import contextlib

    from pytest_queryguard import callsite

    greenlet = pytest.importorskip("greenlet")
    found: list[object] = []
    original = callsite._first_external

    def spy(frame: object, sites: object, *args: object) -> object:
        site = original(frame, sites, *args)  # type: ignore[arg-type]
        found.append(site)
        return site

    monkeypatch.setattr(callsite, "_first_external", spy)
    # ExitStack calls find_callsite from a stdlib frame, so the child
    # greenlet's own stack has no user frame and the parent must be searched.
    stack = contextlib.ExitStack()
    stack.callback(find_callsite)
    greenlet.greenlet(stack.close).switch()
    assert found[0] is None
    site = found[-1]
    assert site is not None
    assert site.function == "test_callsite_found_through_parent_greenlet"  # type: ignore[attr-defined]


def test_a_thread_of_its_own_does_not_ask_greenlet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # greenlet.getcurrent() creates greenlet's state for the thread, and its
    # teardown when the thread ends has crashed free-threaded CPython; a
    # thread's own stack has no parent greenlet to look for.
    import threading

    from pytest_queryguard import callsite

    greenlet = pytest.importorskip("greenlet")
    asked: list[str] = []
    real = greenlet.getcurrent

    def spy() -> object:
        asked.append(threading.current_thread().name)
        return real()

    monkeypatch.setattr(greenlet, "getcurrent", spy)
    frames: list[object] = []
    thread = threading.Thread(
        target=lambda: frames.extend(callsite._parent_greenlet_frames()),
        name="worker",
    )
    thread.start()
    thread.join()
    assert frames == []
    assert "worker" not in asked


def test_a_greenlet_inside_a_thread_still_finds_its_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import contextlib
    import threading

    from pytest_queryguard import callsite

    greenlet = pytest.importorskip("greenlet")
    found: list[object] = []
    original = callsite._first_external

    def spy(frame: object, sites: object, *args: object) -> object:
        site = original(frame, sites, *args)  # type: ignore[arg-type]
        found.append(site)
        return site

    monkeypatch.setattr(callsite, "_first_external", spy)

    def caller_in_the_thread() -> None:
        # As in test_callsite_found_through_parent_greenlet, but in a thread:
        # the child greenlet's stack has no user frame, so the site is found
        # in its parent, the thread's own greenlet.
        stack = contextlib.ExitStack()
        stack.callback(find_callsite)
        greenlet.greenlet(stack.close).switch()

    thread = threading.Thread(target=caller_in_the_thread)
    thread.start()
    thread.join()
    assert found[0] is None
    site = found[-1]
    assert site is not None
    assert site.function == "caller_in_the_thread"  # type: ignore[attr-defined]


def test_callsite_greenlet_lookup_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    broken = types.ModuleType("greenlet")  # no getcurrent(): AttributeError
    monkeypatch.setitem(sys.modules, "greenlet", broken)
    from pytest_queryguard import callsite

    assert list(callsite._parent_greenlet_frames()) == []


def test_internal_answer_is_cached_per_filename(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pytest_queryguard import callsite

    calls: list[str] = []
    real = callsite._classify

    def spy(filename: str) -> bool:
        calls.append(filename)
        return real(filename)

    monkeypatch.setattr(callsite, "_classify", spy)
    monkeypatch.setattr(callsite, "_internal", {})
    name = "/some/project/app/models.py"
    assert callsite._is_internal(name) is False
    assert callsite._is_internal(name) is False
    assert callsite._is_internal("<string>") is True
    assert callsite._is_internal("<string>") is True
    assert calls == [name, "<string>"]


def test_same_location_shares_one_callsite() -> None:
    sites = [find_callsite() for _ in range(3)]  # one line, three calls
    assert sites[0] is not None
    assert sites[0] == sites[1] == sites[2]
    assert sites[0] is sites[1] is sites[2]


def test_different_lines_give_different_callsites() -> None:
    first = find_callsite()
    second = find_callsite()
    assert first is not None and second is not None
    assert first != second
    assert second.lineno == first.lineno + 1


def _where() -> object:
    return find_callsite()


def test_a_line_called_from_two_places_has_the_callers_of_each() -> None:
    first = _where()
    second = _where()
    assert isinstance(first, CallSite) and isinstance(second, CallSite)
    assert first == second  # one location
    assert first.callers and second.callers
    assert second.callers[0].lineno == first.callers[0].lineno + 1


def _through_helper() -> object:
    return _where()


def test_a_line_called_through_a_shared_helper_has_the_callers_of_each() -> None:
    # both paths reach the line from the same helper's line: they differ
    # further out, in a caller that is shown too
    first = _through_helper()
    second = _through_helper()
    assert isinstance(first, CallSite) and isinstance(second, CallSite)
    assert len(first.callers) >= 2 and len(second.callers) >= 2
    assert first.callers[0] == second.callers[0]  # the helper's line
    assert second.callers[1].lineno == first.callers[1].lineno + 1


def _rows() -> Iterator[object]:
    while True:
        yield _where()


def _resume(rows: Iterator[object]) -> object:
    return next(rows)


def _resume_again(rows: Iterator[object]) -> object:
    return next(rows)


def test_a_generator_resumed_from_two_places_has_the_callers_of_each() -> None:
    # the generator's frame is the same object at the same instruction both
    # times, but the frames above it are not
    rows = _rows()
    first = _resume(rows)
    second = _resume_again(rows)
    assert isinstance(first, CallSite) and isinstance(second, CallSite)
    assert [c.function for c in first.callers[:2]] == ["_rows", "_resume"]
    assert [c.function for c in second.callers[:2]] == ["_rows", "_resume_again"]


def test_the_callers_shown_are_those_of_the_n_plus_one(
    pytester: pytest.Pytester,
) -> None:
    # to_entity() reads the relationship for a new object in create(), then
    # for each row of search(): the finding's callers are search's, not those
    # of the create() that ran the line first
    pytester.makepyfile(
        appmod="""
        from sqlalchemy import ForeignKey, create_engine, select
        from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship


        class Base(DeclarativeBase):
            pass


        class Server(Base):
            __tablename__ = "server"
            id: Mapped[int] = mapped_column(primary_key=True)
            tags: Mapped[list["Tag"]] = relationship()


        class Tag(Base):
            __tablename__ = "tag"
            id: Mapped[int] = mapped_column(primary_key=True)
            server_id: Mapped[int] = mapped_column(ForeignKey("server.id"))


        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)


        def to_entity(server):
            return [tag.id for tag in server.tags]


        def create():
            with Session(engine) as session:
                server = Server()
                session.add(server)
                session.flush()
                entity = to_entity(server)
                session.commit()
                return entity


        def search():
            with Session(engine) as session:
                return [to_entity(s) for s in session.scalars(select(Server))]
        """,
        test_app="""
        from appmod import create, search


        def test_search():
            create()
            create()
            search()
        """,
    )
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(
        [
            "*first at appmod.py:* in to_entity",
            "*called from appmod.py:* in search",
            "*called from test_app.py:* in test_search",
        ]
    )
    assert "in create" not in result.stdout.str()


def test_callsite_cache_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    from pytest_queryguard import callsite

    monkeypatch.setattr(callsite, "_sites", {})
    monkeypatch.setattr(callsite, "_MAX_SITES", 2)
    for _ in range(5):
        find_callsite()
        find_callsite()
        find_callsite()
    assert len(callsite._sites) <= 2
    site = find_callsite()
    assert site is not None and site.function == "test_callsite_cache_is_bounded"


def test_a_comprehension_is_named_after_the_function_it_is_in(
    pytester: pytest.Pytester,
) -> None:
    # Before 3.12 a list comprehension runs in a frame of its own; the report
    # names the enclosing function, with no extra "called from" line, as on
    # 3.12 and later.
    pytester.makepyfile(
        test_comp="""
        from sqlalchemy import ForeignKey, create_engine, select
        from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship


        class Base(DeclarativeBase):
            pass


        class Customer(Base):
            __tablename__ = "customer"
            id: Mapped[int] = mapped_column(primary_key=True)
            name: Mapped[str]


        class Order(Base):
            __tablename__ = "orders"
            id: Mapped[int] = mapped_column(primary_key=True)
            customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id"))
            customer: Mapped[Customer] = relationship()


        def names(session):
            return [o.customer.name for o in session.scalars(select(Order))]


        def test_names():
            engine = create_engine("sqlite://")
            Base.metadata.create_all(engine)
            with Session(engine) as session:
                session.add_all(
                    [Order(id=n, customer=Customer(id=n, name="c")) for n in range(3)]
                )
                session.commit()
            with Session(engine) as session:
                names(session)
        """
    )
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(failed=1)
    out = result.stdout.str()
    assert "<listcomp>" not in out
    result.stdout.fnmatch_lines(
        [
            "*first at test_comp.py:* in names",
            "*called from test_comp.py:* in test_names",
        ]
    )


class _AppSession:
    """Stands in for a Session subclass in the application's own code."""

    site: object = None

    def execute(self) -> object:
        self.site = find_callsite()
        return self.site

    def exec(self) -> object:
        return self.execute()


def _session_class() -> type:
    from sqlalchemy.orm import Session

    return type("AppSession", (_AppSession, Session), {})


def test_a_session_subclass_method_is_not_the_call_site() -> None:
    # SQLModel's Session (and many applications') overrides execute() in code
    # outside site-packages; the call site is the code that called the session,
    # so two queries at two lines are not taken for one query line.
    session = _session_class()()
    site = session.exec()
    expected = inspect.currentframe().f_lineno - 1  # type: ignore[union-attr]
    assert site is not None
    assert site.function == "test_a_session_subclass_method_is_not_the_call_site"
    assert site.lineno == expected
    # nor one of its callers
    assert all(caller.function not in ("exec", "execute") for caller in site.callers)


class _Repository:
    def execute(self) -> object:
        return find_callsite()


def test_a_method_of_another_class_is_still_the_call_site() -> None:
    site = _Repository().execute()
    assert site is not None
    assert site.function == "execute"  # type: ignore[attr-defined]


def test_a_session_method_is_the_call_site_when_nothing_else_is() -> None:
    # In a thread whose target is the session method, every frame above it is
    # the standard library's: the method is kept rather than no call site.
    import threading

    session = _session_class()()
    thread = threading.Thread(target=session.execute)
    thread.start()
    thread.join()
    assert session.site is not None
    assert session.site.function == "execute"  # type: ignore[attr-defined]


def test_a_comprehension_in_a_session_method_is_passed_over() -> None:
    class Many(_AppSession):
        def many(self) -> list[object]:
            return [find_callsite() for _ in range(2)]

    from sqlalchemy.orm import Session

    session = type("ManySession", (Many, Session), {})()
    sites = session.many()
    expected = inspect.currentframe().f_lineno - 1  # type: ignore[union-attr]
    assert sites[0] is not None
    assert sites[0].lineno == expected  # type: ignore[attr-defined]


@pytest.mark.parametrize("package", ["rest_framework", "django", "sqlalchemy"])
def test_an_orm_library_imported_late_is_a_known_library(
    monkeypatch: pytest.MonkeyPatch, package: str
) -> None:
    from pytest_queryguard import callsite

    # prefixes computed before the package was imported (no entry for it)
    monkeypatch.setattr(callsite, "_prefixes", ("/nowhere/",))
    path = f"/venv/lib/python3.13/site-packages/{package}/serializers.py"
    assert callsite._known_library(path)
    other = "/venv/lib/python3.13/site-packages/myapp/views.py"
    assert not callsite._known_library(other)


def test_an_installed_app_under_the_venv_stdlib_prefix_is_a_library(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pytest_queryguard import callsite

    # uv venvs: sysconfig's "platstdlib" is the venv's lib/pythonX.Y, the
    # parent of site-packages
    monkeypatch.setattr(callsite, "_prefixes", ("/venv/lib/python3.13/",))
    app = "/venv/lib/python3.13/site-packages/myapp/views.py"
    assert not callsite._known_library(app)
    assert callsite._known_library(
        "/venv/lib/python3.13/site-packages/sqlalchemy/orm/session.py"
    )


SCRIPT = """
import sys
import unittest

from pytest_queryguard import callsite


class Walk(unittest.TestCase):
    def test_walk(self):
        names = [f.f_code.co_name for f in callsite._app_frames(sys._getframe())]
        print("FRAMES", names)


class AsyncWalk(unittest.IsolatedAsyncioTestCase):
    async def test_walk(self):
        names = [f.f_code.co_name for f in callsite._app_frames(sys._getframe())]
        print("FRAMES", names)


def main():
    unittest.main(module=__name__, exit=False, verbosity=0)


if __name__ == "__main__":
    main()
"""


def test_the_walk_stops_at_unittest_without_pytest(pytester: pytest.Pytester) -> None:
    # manage.py test and python -m unittest run tests with no pluggy frame
    # above them: the script that started the run is not the application
    pytester.makepyfile(walk=SCRIPT)
    result = pytester.run(sys.executable, "walk.py")
    frames = [line for line in result.outlines + result.errlines if "FRAMES" in line]
    assert frames == ["FRAMES ['test_walk']", "FRAMES ['test_walk']"], (
        result.outlines + result.errlines
    )
