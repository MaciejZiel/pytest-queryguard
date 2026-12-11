"""The experimental static check, python -m pytest_queryguard.lint."""

from __future__ import annotations

import json
import os
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

from pytest_queryguard import lint

MODELS = """
from __future__ import annotations

from sqlalchemy import ForeignKey
from sqlalchemy.ext.associationproxy import association_proxy
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Country(Base):
    __tablename__ = "countries"
    id: Mapped[int] = mapped_column(primary_key=True)


class Address(Base):
    __tablename__ = "addresses"
    id: Mapped[int] = mapped_column(primary_key=True)
    country_id: Mapped[int] = mapped_column(ForeignKey("countries.id"))
    country: Mapped[Country] = relationship()


class Customer(Base):
    __tablename__ = "customers"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    address_id: Mapped[int] = mapped_column(ForeignKey("addresses.id"))
    address: Mapped[Address] = relationship()
    orders: Mapped[list[Order]] = relationship(back_populates="customer")
    order_ids = association_proxy("orders", "id")


class Product(Base):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(primary_key=True)


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    customer: Mapped[Customer] = relationship(back_populates="orders")
    items: Mapped[list[Item]] = relationship()
    notes: Mapped[list[Note]] = relationship(lazy="selectin")
    audits: Mapped[list[Audit]] = relationship(lazy="raise")
    events: Mapped[list[Event]] = relationship(lazy="dynamic")
    payer: Mapped[Customer] = relationship(lazy="joined", foreign_keys=[customer_id], viewonly=True)
    shipments: Mapped[list[Shipment]] = relationship(lazy="immediate")


class Item(Base):
    __tablename__ = "items"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    product: Mapped[Product] = relationship()


class Note(Base):
    __tablename__ = "notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"))


class Audit(Base):
    __tablename__ = "audits"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"))


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"))


class Shipment(Base):
    __tablename__ = "shipments"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"))
"""

MODULE = "queryguard_lint_models"


@pytest.fixture(scope="module")
def models(tmp_path_factory: pytest.TempPathFactory) -> Iterator[lint.Models]:
    root = tmp_path_factory.mktemp("models")
    (root / f"{MODULE}.py").write_text(MODELS, encoding="utf-8")
    sys.path.insert(0, str(root))
    try:
        yield lint.load_models([MODULE])
    finally:
        sys.path.remove(str(root))


HEADER = f"""\
import sqlalchemy as sa
from sqlalchemy import orm, select
from sqlalchemy.orm import (
    Load, contains_eager, defaultload, joinedload, lazyload, load_only, raiseload,
    selectinload,
)
from {MODULE} import Customer, Item, Order
"""


def found(models: lint.Models, code: str) -> list[str]:
    source = HEADER + textwrap.dedent(code)
    return [f.relationship for f in lint.lint_source(source, "app.py", models)]


# --- what is reported ---


@pytest.mark.parametrize(
    "query",
    [
        "session.scalars(select(Order)).all()",
        "session.scalars(select(Order))",
        "session.scalars(select(Order).where(Order.id > 1).order_by(Order.id))",
        "session.execute(select(Order)).scalars().all()",
        "session.execute(select(Order)).scalars()",
        "session.scalars(select(Order)).unique().all()",
        "session.query(Order).filter(Order.id > 1).all()",
        "session.query(Order).filter_by(id=1)",
        "db.session.query(Order).order_by(Order.id).limit(10)",
        "list(session.scalars(select(Order)))",
        "Order.query.filter_by(id=1).all()",
        "session.scalars(sa.select(Order))",
        "session.scalars(select(Order).options(load_only(Order.id)))",
    ],
)
def test_a_lazy_many_to_one_read_in_a_loop_over_a_query(
    models: lint.Models, query: str
) -> None:
    code = f"""
    def names(session, db):
        out = []
        for order in {query}:
            out.append(order.customer.name)
        return out
    """
    assert found(models, code) == ["Order.customer"]


def test_sqlmodel_exec_returns_objects(models: lint.Models) -> None:
    # SQLModel's Session.exec(select(C)) yields C objects, like scalars()
    source = textwrap.dedent(
        f"""\
        from sqlmodel import Session, select
        from {MODULE} import Order

        def names(session):
            return [order.customer.name for order in session.exec(select(Order))]
        """
    )
    found_ = lint.lint_source(source, "app.py", models)
    assert [f.relationship for f in found_] == ["Order.customer"]


def test_exec_without_sqlmodel_is_not_a_query(models: lint.Models) -> None:
    # without SQLModel, .exec() is someone else's method
    assert (
        found(
            models,
            """
        def names(runner):
            return [order.customer.name for order in runner.exec(select(Order))]
        """,
        )
        == []
    )


def test_the_finding_has_the_lines_and_the_fix(models: lint.Models) -> None:
    source = HEADER + textwrap.dedent(
        """
        def names(session):
            rows = session.scalars(select(Order)).all()
            for order in rows:
                print(order.customer.name)
        """
    )
    (finding,) = lint.lint_source(source, "app.py", models)
    head = len(HEADER.splitlines())
    assert finding.line == head + 5
    assert finding.column == len("        print(order.") + 1
    assert finding.loop_line == head + 4
    assert finding.query_line == head + 3
    assert finding.function == "names"
    assert finding.fix == "select(Order).options(joinedload(Order.customer))"


def test_a_collection_gets_selectinload(models: lint.Models) -> None:
    source = HEADER + textwrap.dedent(
        """
        for customer in session.scalars(select(Customer)):
            print(len(customer.orders))
        """
    )
    (finding,) = lint.lint_source(source, "app.py", models)
    assert finding.function == "<module>"
    assert finding.fix == "select(Customer).options(selectinload(Customer.orders))"


def test_the_statement_and_the_result_may_be_variables(models: lint.Models) -> None:
    code = """
    def f(session):
        stmt = select(Order).where(Order.id > 0)
        result = session.execute(stmt)
        orders: list[Order] = result.scalars().all()
        for i, order in enumerate(orders):
            order.items
    """
    assert found(models, code) == ["Order.items"]


@pytest.mark.parametrize(
    "comprehension",
    [
        "[o.customer.name for o in session.scalars(select(Order))]",
        "{o.id: o.customer for o in session.scalars(select(Order))}",
        "set(o.customer for o in session.scalars(select(Order)) if o.id)",
        "[o.id for o in session.scalars(select(Order)) if o.customer.name]",
    ],
)
def test_comprehensions(models: lint.Models, comprehension: str) -> None:
    assert found(models, f"def f(session):\n    return {comprehension}\n") == [
        "Order.customer"
    ]


@pytest.mark.skipif(
    sys.version_info < (3, 15), reason="dict unpacking in comprehensions is 3.15+"
)
def test_a_dict_comprehension_that_unpacks(models: lint.Models) -> None:
    # PEP 798: {**d for d in ...} is a DictComp without a value
    code = "def f(session):\n    return {**o.customer.extra for o in session.scalars(select(Order))}\n"
    assert found(models, code) == ["Order.customer"]


def test_async_sessions(models: lint.Models) -> None:
    code = """
    async def f(session):
        result = await session.scalars(select(Order))
        for order in result:
            order.customer
        for order in (await session.execute(select(Order))).scalars().all():
            order.items
        async for order in await session.stream_scalars(select(Customer)):
            await order.awaitable_attrs.orders
    """
    assert found(models, code) == ["Order.customer", "Order.items", "Customer.orders"]


def test_each_step_of_a_chain_is_reported(models: lint.Models) -> None:
    source = HEADER + textwrap.dedent(
        """
        for order in session.scalars(select(Order)):
            print(order.customer.address.country.id)
        """
    )
    findings = lint.lint_source(source, "app.py", models)
    assert [f.relationship for f in findings] == [
        "Order.customer",
        "Customer.address",
        "Address.country",
    ]
    assert findings[-1].fix == (
        "select(Order).options(joinedload(Order.customer)"
        ".joinedload(Customer.address).joinedload(Address.country))"
    )


def test_a_step_after_a_loaded_one(models: lint.Models) -> None:
    code = """
    for order in session.scalars(select(Order).options(joinedload(Order.customer))):
        print(order.customer.address)
    """
    assert found(models, code) == ["Customer.address"]


def test_a_nested_loop_over_a_collection(models: lint.Models) -> None:
    source = HEADER + textwrap.dedent(
        """
        for order in session.scalars(select(Order)):
            for item in order.items:
                print(item.product)
        """
    )
    findings = lint.lint_source(source, "app.py", models)
    assert [f.relationship for f in findings] == ["Order.items", "Item.product"]
    assert findings[1].fix == (
        "select(Order).options(selectinload(Order.items).joinedload(Item.product))"
    )
    assert findings[1].loop_line == findings[0].line


def test_a_nested_loop_over_a_loaded_collection(models: lint.Models) -> None:
    code = """
    for order in session.scalars(select(Order).options(selectinload(Order.items))):
        for item in order.items:
            print(item.product)
    """
    assert found(models, code) == ["Item.product"]


def test_lazyload_and_defaultload_keep_it_lazy(models: lint.Models) -> None:
    code = """
    stmt = select(Order).options(lazyload(Order.customer), defaultload(Order.items))
    for order in session.scalars(stmt):
        order.customer
        order.items
    """
    assert found(models, code) == ["Order.customer", "Order.items"]


def test_one_finding_per_relationship_and_loop(models: lint.Models) -> None:
    code = """
    for order in session.scalars(select(Order)):
        a = order.customer.name
        b = order.customer.id
    """
    assert found(models, code) == ["Order.customer"]


def test_a_return_in_a_nested_branch_only_skips_that_branch(
    models: lint.Models,
) -> None:
    code = """
    def f(session):
        for order in session.scalars(select(Order)):
            if order.customer.name == "x":
                return order.items
    """
    assert found(models, code) == ["Order.customer"]


# --- what is not reported ---


@pytest.mark.parametrize(
    "option",
    [
        "selectinload(Order.customer)",
        "joinedload(Order.customer, innerjoin=True)",
        "raiseload(Order.customer)",
        'raiseload("*")',
        "contains_eager(Order.customer)",
        "joinedload(Order.customer).load_only(Customer.name)",
        "selectinload(Order.customer.of_type(Customer))",
        "*options",
        "my_options()",
        "opts",
    ],
)
def test_an_option_that_loads_it_or_is_not_understood(
    models: lint.Models, option: str
) -> None:
    code = f"""
    def f(session, options, opts):
        for order in session.scalars(select(Order).options({option})):
            order.customer
    """
    assert found(models, code) == []


def test_relationships_that_are_not_lazy_select(models: lint.Models) -> None:
    code = """
    for order in session.scalars(select(Order)):
        order.notes, order.audits, order.events.all(), order.payer
        order.customer_id
    """
    assert found(models, code) == []


@pytest.mark.parametrize(
    "code",
    [
        # not a query
        "def f(orders):\n    for o in orders:\n        o.customer\n",
        "for o in session.get(Order, 1).items:\n    o.customer\n",
        # rows, more than one entity, a single object
        "for o in session.execute(select(Order)):\n    o.customer\n",
        "for o in session.scalars(select(Order, Customer)):\n    o.customer\n",
        "for o in [session.scalars(select(Order)).first()]:\n    o.customer\n",
        # the statement comes from elsewhere
        (
            "def f(session, stmt):\n    for o in session.scalars(stmt):\n"
            "        o.customer\n"
        ),
        # assigned twice: may not be the query
        (
            "rows = session.scalars(select(Order)).all()\nrows = other()\n"
            "for o in rows:\n    o.customer\n"
        ),
        (
            "rows = session.scalars(select(Order)).all()\nrows += other()\n"
            "for o in rows:\n    o.customer\n"
        ),
        # assigned after the loop
        (
            "def f(session):\n    for o in rows:\n        o.customer\n"
            "    rows = session.scalars(select(Order)).all()\n"
        ),
        # the loop variable changes in the body
        (
            "for o in session.scalars(select(Order)):\n    o = o.items[0]\n"
            "    o.customer\n"
        ),
        # written, not read; in a function that may not run per row
        "for o in session.scalars(select(Order)):\n    o.customer = None\n",
        "for o in session.scalars(select(Order)):\n    f = lambda: o.customer\n",
        # runs once: the loop ends there
        "for o in session.scalars(select(Order)):\n    print(o.customer)\n    break\n",
        (
            "def f(session):\n    for o in session.scalars(select(Order)):\n"
            "        if o.id == 1:\n            return o.customer.name\n"
        ),
        (
            "for o in session.scalars(select(Order)):\n    if o.id:\n"
            "        x = o.customer\n        raise ValueError(x)\n"
        ),
        # not a relationship
        "for o in session.scalars(select(Order)):\n    o.query\n",
        # an unknown class, an aliased entity
        "for o in session.scalars(select(Unknown)):\n    o.customer\n",
        "for o in session.scalars(select(aliased(Order))):\n    o.customer\n",
    ],
)
def test_not_reported(models: lint.Models, code: str) -> None:
    assert found(models, code) == []


def test_a_break_in_a_nested_loop_still_counts(models: lint.Models) -> None:
    code = """
    for order in session.scalars(select(Order)):
        for item in order.items:
            print(order.customer)
            break
    """
    assert found(models, code) == ["Order.items", "Order.customer"]


@pytest.mark.parametrize(
    "code",
    [
        (
            "for o in session.scalars(select(Order)):\n"
            "    o.customer  # queryguard: ignore\n"
        ),
        (
            "for o in session.scalars(select(Order)):  # queryguard: ignore\n"
            "    o.customer\n    o.items\n"
        ),
        (
            "for o in session.scalars(select(Order)):\n"
            "    o.customer.name  # queryguard:ignore[relationship]\n"
            "    o.customer.id\n"
        ),
    ],
)
def test_suppression_comment(models: lint.Models, code: str) -> None:
    assert found(models, code) == []


def test_a_suppression_on_another_relationship_does_not_count(
    models: lint.Models,
) -> None:
    code = """
    for o in session.scalars(select(Order)):
        o.customer  # queryguard: ignore
        o.items
    """
    assert found(models, code) == ["Order.items"]


def test_a_class_name_used_twice_is_resolved_by_its_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("dup_a", "dup_b"):
        lazy = "select" if name == "dup_a" else "selectin"
        (tmp_path / f"{name}.py").write_text(
            textwrap.dedent(
                f"""
                from sqlalchemy import ForeignKey
                from sqlalchemy.orm import DeclarativeBase, Mapped
                from sqlalchemy.orm import mapped_column, relationship

                class Base(DeclarativeBase):
                    pass

                class Parent(Base):
                    __tablename__ = "parent"
                    id: Mapped[int] = mapped_column(primary_key=True)

                class Child(Base):
                    __tablename__ = "child"
                    id: Mapped[int] = mapped_column(primary_key=True)
                    parent_id: Mapped[int] = mapped_column(ForeignKey("parent.id"))
                    parent: Mapped[Parent] = relationship(lazy="{lazy}")
                """
            ),
            encoding="utf-8",
        )
    monkeypatch.syspath_prepend(str(tmp_path))
    models = lint.load_models(["dup_a", "dup_b"])
    loop = "from sqlalchemy import select\nfor c in session.scalars(select(Child)):\n    c.parent\n"
    found_a = lint.lint_source(f"from dup_a import Child\n{loop}", "x.py", models)
    found_b = lint.lint_source(f"from dup_b import Child\n{loop}", "x.py", models)
    unknown = lint.lint_source(loop, "x.py", models)
    assert [f.relationship for f in found_a] == ["Child.parent"]
    assert found_b == unknown == []


# --- the command line ---


@pytest.fixture
def project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, models: lint.Models
) -> Path:
    del models  # imported once, by the fixture
    app = tmp_path / "app"
    app.mkdir()
    (app / "orders.py").write_text(
        HEADER + "\ndef f(session):\n    for o in session.scalars(select(Order)):\n"
        "        print(o.customer.name)\n",
        encoding="utf-8",
    )
    (app / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (app / "broken.py").write_text("def (:\n", encoding="utf-8")
    hidden = app / ".venv"
    hidden.mkdir()
    (hidden / "skipped.py").write_text(
        HEADER + "for o in session.scalars(select(Order)):\n    o.items\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_text_output_and_exit_status(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert lint.main(["--models", MODULE, "app"]) == 1
    out, err = capsys.readouterr()
    assert out.startswith("app/orders.py:11:")
    assert "Order.customer is lazy-loaded once per row (N+1)" in out
    assert "rule: queryguard/static-relationship-load  label: Order.customer" in out
    assert "select(Order).options(joinedload(Order.customer))" in out
    assert out.endswith("1 finding in 3 files\n")
    assert "skipped app/broken.py" in err
    assert lint.main(["--models", MODULE, "app/ok.py"]) == 0
    assert "0 findings in 1 file\n" in capsys.readouterr().out


def test_json_output(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_file = project / "lint.json"
    args = ["--models", MODULE, "--format", "json", "--output", str(out_file), "app"]
    assert lint.main(args) == 1
    out = capsys.readouterr().out
    assert out == out_file.read_text(encoding="utf-8")
    data = json.loads(out)
    assert data["format"] == 1
    assert data["files"] == 3
    assert data["errors"][0].startswith("app/broken.py: ")
    assert data["findings"] == [
        {
            "rule": "queryguard/static-relationship-load",
            "file": "app/orders.py",
            "line": 11,
            "column": 17,
            "loop_line": 10,
            "query_line": 10,
            "function": "f",
            "relationship": "Order.customer",
            "path": ["Order.customer"],
            "query_class": "Order",
            "fix": "select(Order).options(joinedload(Order.customer))",
        }
    ]


def test_sarif_output(
    project: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_WORKSPACE", str(project.parent))
    assert lint.main(["--models", MODULE, "--format", "sarif", "app"]) == 1
    doc = json.loads(capsys.readouterr().out)
    assert doc["version"] == "2.1.0"
    run = doc["runs"][0]
    assert [r["id"] for r in run["tool"]["driver"]["rules"]] == [lint.RULE_ID]
    (result,) = run["results"]
    assert result["ruleId"] == lint.RULE_ID
    assert result["level"] == "warning"
    location = result["locations"][0]["physicalLocation"]
    assert location["artifactLocation"]["uri"] == f"{project.name}/app/orders.py"
    assert location["region"] == {"startLine": 11, "startColumn": 17}
    assert "joinedload(Order.customer)" in result["message"]["text"]
    assert len(result["partialFingerprints"]["queryguardIdentity/v1"]) == 64


def test_github_output(
    project: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_WORKSPACE", str(project.parent))
    assert lint.main(["--models", MODULE, "--format", "github", "app"]) == 1
    out, err = capsys.readouterr()
    lines = out.splitlines()
    assert len(lines) == 3
    warning, notice, summary = lines
    # paths relative to the repository root, as annotations need them
    assert warning.startswith(
        f"::warning file={project.name}/app/orders.py,line=11,col=17,"
        "title=N+1%3A Order.customer (queryguard)::"
    )
    message = warning.split("::", 2)[2]
    assert "\n" not in message
    assert message == (
        "Order.customer is lazy-loaded once per row (N+1) in the loop at line 10 "
        "over the query at line 10 in f.%0AFix: load it with the parent query, "
        "e.g. select(Order).options(joinedload(Order.customer))"
        "%0ARule: queryguard/static-relationship-load"
    )
    assert notice.startswith("::notice::queryguard lint skipped app/broken.py: ")
    assert summary == "queryguard lint (experimental): 1 finding in 3 files"
    assert "skipped app/broken.py" in err
    monkeypatch.delenv("GITHUB_WORKSPACE")
    assert lint.main(["--models", MODULE, "--format", "github", "app"]) == 1
    assert "::warning file=app/orders.py,line=11," in capsys.readouterr().out


def test_github_output_escapes_workflow_command_text() -> None:
    finding = lint.Finding(
        file="a,b:c%d\nnext.py",
        line=3,
        column=5,
        loop_line=2,
        query_line=2,
        function="f",
        root="Order",
        path=(("Order.customer", True),),
    )
    out = lint.to_github(lint.Report([finding], 1, ["x%y\nz: bad"]))
    warning, notice, _ = out.splitlines()
    assert warning.startswith("::warning file=a%2Cb%3Ac%25d%0Anext.py,line=3,col=5,")
    assert notice == "::notice::queryguard lint skipped x%25y%0Az: bad"


def test_github_paths_are_relative_to_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "backend").mkdir(parents=True)
    monkeypatch.chdir(repo / "backend")

    def path(file: str, workspace: str | None) -> str:
        finding = lint.Finding(
            file=file,
            line=1,
            column=1,
            loop_line=1,
            query_line=1,
            function="f",
            root="Order",
            path=(("Order.customer", True),),
        )
        out = lint.to_github(lint.Report([finding], 1), workspace)
        return out.split("file=", 1)[1].split(",line=", 1)[0]

    # from the working directory, also above it
    assert path("app/a.py", str(repo)) == "backend/app/a.py"
    assert path("../shared/q.py", str(repo)) == "shared/q.py"
    assert path(str(repo / "lib" / "a.py"), str(repo)) == "lib/a.py"
    # outside the workspace: absolute, also when the report has it relative
    outside = str(tmp_path / "elsewhere" / "a.py")
    assert path(outside, str(repo)) == lint._escape_property(outside)
    assert path("../../elsewhere/a.py", str(repo)) == lint._escape_property(
        Path(os.path.abspath(outside)).as_posix()
    )
    # a symlink in the repository to a directory outside it: as written
    try:
        (repo / "linked").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    except OSError:  # Windows without the symlink privilege
        pass
    else:
        assert path("../linked/a.py", str(repo)) == "linked/a.py"
    # outside GitHub Actions: as the report has it
    assert path("app/a.py", None) == "app/a.py"


def test_paths_outside_the_working_directory_are_normalised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "backend" / "app").mkdir(parents=True)
    (repo / "shared").mkdir()
    (tmp_path / "other").mkdir()
    monkeypatch.chdir(repo / "backend")
    show = lint.display_path
    # below the working directory: relative, however it is spelled
    assert show(Path("app/../app/a.py")) == "app/a.py"
    assert show(repo / "backend" / "app" / "a.py") == "app/a.py"
    # above it: relative, with the ".." of the spelling taken out
    assert show(Path("../shared/../shared/q.py")) == "../shared/q.py"
    assert show(repo / "shared" / "q.py") == "../shared/q.py"
    assert show(Path("../../other/./x.py")) == "../../other/x.py"
    assert show(tmp_path / "other" / "x.py") == "../../other/x.py"
    try:
        (repo / "backend" / "app" / "link").symlink_to(
            tmp_path / "other" / "dir", target_is_directory=True
        )
        (repo / "linked").symlink_to(tmp_path / "other", target_is_directory=True)
    except OSError:  # Windows without the symlink privilege
        return
    # ".." after a symlink: the file it leads to, not app/x.py (Windows takes
    # ".." out of a path before it follows symlinks, so there it is app/x.py)
    if sys.platform != "win32":
        assert show(Path("app/link/../x.py")) == "../../other/x.py"
    # a symlink in the repository to a directory outside it: as written
    assert show(Path("../linked/x.py")) == "../linked/x.py"


def _sarif_location(file: str, workspace: str | None) -> tuple[str, str]:
    finding = lint.Finding(
        file=file,
        line=1,
        column=1,
        loop_line=1,
        query_line=1,
        function="f",
        root="Order",
        path=(("Order.customer", True),),
    )
    (result,) = lint.to_sarif(lint.Report([finding], 1), workspace=workspace)["runs"][
        0
    ]["results"]
    uri = result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
    return uri, result["partialFingerprints"]["queryguardIdentity/v1"]


def test_sarif_paths_outside_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "backend").mkdir(parents=True)
    monkeypatch.chdir(repo / "backend")
    other = (tmp_path / "other" / "x.py").as_uri()
    # in the repository, above the working directory: relative to its root
    assert _sarif_location("../shared/q.py", str(repo))[0] == "shared/q.py"
    # outside it: an absolute file URI, not "backend/../../other/x.py"
    uri, digest = _sarif_location("../../other/x.py", str(repo))
    assert uri == other
    # outside GitHub Actions: relative to the working directory below it,
    # absolute above it
    assert _sarif_location("app/a.py", None)[0] == "app/a.py"
    assert _sarif_location("../../other/x.py", None) == (other, digest)
    # the absolute spelling of the same file has the same fingerprint
    shown = lint.display_path(tmp_path / "other" / "x.py")
    assert _sarif_location(shown, str(repo)) == (other, digest)
    # the working directory outside the workspace (another checkout, a stale
    # GITHUB_WORKSPACE): relative to the working directory, as before
    elsewhere = tmp_path / "checkout"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert _sarif_location("app/a.py", str(repo))[0] == "app/a.py"
    monkeypatch.chdir(repo / "backend")
    # a symlink in the repository to a directory outside it: as written
    try:
        (repo / "linked").symlink_to(tmp_path / "other", target_is_directory=True)
    except OSError:  # Windows without the symlink privilege
        pass
    else:
        assert _sarif_location("../linked/x.py", str(repo))[0] == "linked/x.py"


def test_errors(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert lint.main(["--models", "no_such_module_here", "app"]) == 2
    assert "cannot import no_such_module_here" in capsys.readouterr().err
    assert lint.main(["--models", "json", "app"]) == 2
    assert "no mapped classes found in json" in capsys.readouterr().err
    assert lint.main(["--models", MODULE, "missing"]) == 2
    assert "missing does not exist" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        lint.main(["app"])  # --models (or --django-settings) is required
    assert "one of --models or --django-settings is required" in (
        capsys.readouterr().err
    )


def test_a_many_to_one_whose_targets_were_loaded_first(models: lint.Models) -> None:
    # the identity map answers order.customer; order.items still runs queries
    code = """
    def f(session):
        customers = session.scalars(select(Customer)).all()
        for order in session.scalars(select(Order)):
            order.customer, order.items
    """
    assert found(models, code) == ["Order.items"]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            "session.query(Order).options(joinedload(Order.customer))",
            ["Customer.address"],
        ),
        (
            "session.query(Order).options(lazyload(Order.customer))",
            ["Order.customer", "Customer.address"],
        ),
        (
            "session.scalars(select(Order).options(Load(Order).joinedload(Order.customer)))",
            ["Customer.address"],
        ),
        (
            (
                "session.scalars(select(Order).options(defaultload(Order.customer)"
                ".joinedload(Customer.address)))"
            ),
            ["Order.customer"],
        ),
        (
            (
                "session.scalars(select(Order).options(joinedload(Order.customer)"
                ".options(joinedload(Customer.address), load_only(Customer.id))))"
            ),
            [],
        ),
        (
            (
                "session.scalars(select(Order).options(joinedload(Order.customer)"
                ".options(lazyload(Customer.address))))"
            ),
            ["Customer.address"],
        ),
        (
            (
                "session.scalars(select(Order).options(joinedload(Order.customer)"
                ".options(helper())))"
            ),
            [],
        ),
        (
            (
                "session.scalars(select(Order).options("
                'defaultload(Order.customer).raiseload("*")))'
            ),
            ["Order.customer"],
        ),
        ("session.scalars(select(m.Order))", ["Order.customer", "Customer.address"]),
    ],
)
def test_loader_option_paths(
    models: lint.Models, query: str, expected: list[str]
) -> None:
    code = f"""
    import {MODULE} as m
    for order in {query}:
        order.customer.address
    """
    assert found(models, code) == expected


def test_a_nested_loop_through_a_many_to_one(models: lint.Models) -> None:
    code = """
    for order in session.scalars(select(Order).options(joinedload(Order.customer))):
        for other in order.customer.orders:
            other.items
        for x in order.customer.address.country:  # not a collection
            x.y
    """
    assert found(models, code) == [
        "Customer.orders",
        "Order.items",
        "Customer.address",
        "Address.country",
    ]


@pytest.mark.parametrize(
    "code",
    [
        "def f(*args, **kwargs):\n    for o in args:\n        o.customer\n",
        "def f(session):\n    global rows\n    for o in rows:\n        o.customer\n",
        "try:\n    pass\nexcept E as rows:\n    pass\nfor o in rows:\n    o.customer\n",
        "for (a, o) in zip(x, session.scalars(select(Order))):\n    o.customer\n",
        "for o in session.query(Order, Customer):\n    o.customer\n",
        (
            "for o in session.scalars(select(Order).union(select(Order))):\n"
            "    o.customer\n"
        ),
        "for o in session.scalars(select(Order)).first().items:\n    o.customer\n",
    ],
)
def test_more_that_is_not_reported(models: lint.Models, code: str) -> None:
    assert found(models, code) == []


def test_a_self_referential_many_to_one_is_not_taken_as_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tree_models.py").write_text(
        textwrap.dedent(
            """
            from __future__ import annotations
            from sqlalchemy import ForeignKey
            from sqlalchemy.orm import DeclarativeBase, Mapped
            from sqlalchemy.orm import mapped_column, relationship

            class Base(DeclarativeBase):
                pass

            class Node(Base):
                __tablename__ = "nodes"
                id: Mapped[int] = mapped_column(primary_key=True)
                parent_id: Mapped[int | None] = mapped_column(ForeignKey("nodes.id"))
                parent: Mapped[Node | None] = relationship(remote_side=[id])
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    models = lint.load_models(["tree_models"])
    source = (
        "from sqlalchemy import select\nfrom tree_models import Node\n"
        "def f(session):\n"
        "    stmt = select(Node).where(Node.id > 3)\n"
        "    for node in session.scalars(stmt):\n"
        "        node.parent\n"
    )
    assert [f.relationship for f in lint.lint_source(source, "x.py", models)] == [
        "Node.parent"
    ]


def test_review_regressions(models: lint.Models) -> None:
    # an option chained on a variable is not understood: nothing is reported
    assert (
        found(
            models,
            """
        opt = selectinload(Order.items)
        for o in session.scalars(select(Order).options(opt.joinedload(Item.product))):
            for i in o.items:
                i.product
        """,
        )
        == []
    )
    # orm.selectinload is SQLAlchemy's
    assert (
        found(
            models,
            """
        for o in session.scalars(select(Order).options(orm.selectinload(Order.items))):
            o.items
        """,
        )
        == []
    )
    # names that refer to each other do not recurse
    assert (
        found(
            models,
            """
        a = b.where(1)
        b = a.where(2)
        for o in session.scalars(b):
            o.customer
        """,
        )
        == []
    )
    # an explicit lazyload() wins over a wildcard
    assert found(
        models,
        """
        stmt = select(Order).options(joinedload("*"), lazyload(Order.customer))
        for o in session.scalars(stmt):
            o.customer, o.items
        """,
    ) == ["Order.customer"]
    # a filtered query of the target does not put all of them in the Session
    assert found(
        models,
        """
        def f(session):
            one = session.scalars(select(Customer).where(Customer.id == 1)).first()
            for o in session.scalars(select(Order)):
                o.customer
        """,
    ) == ["Order.customer"]
    # the else of a nested loop that breaks leaves the outer loop
    assert (
        found(
            models,
            """
        for o in session.scalars(select(Order)):
            for x in range(3):
                pass
            else:
                break
            o.customer
        """,
        )
        == []
    )
    # select() of something that is not SQLAlchemy
    assert (
        found(
            models,
            """
        class Repo:
            def f(self, session):
                for o in session.scalars(self.select(Order)):
                    o.customer
        """,
        )
        == []
    )


def test_the_column_counts_characters(models: lint.Models) -> None:
    source = HEADER + (
        "for o in session.scalars(select(Order)):\n"
        '    print("Zamówienie żółć", o.customer)\n'
    )
    (finding,) = lint.lint_source(source, "app.py", models)
    assert finding.column == len('    print("Zamówienie żółć", o.') + 1


def test_bindings_in_a_nested_scope_do_not_rebind_the_loop_variable(
    models: lint.Models,
) -> None:
    assert found(
        models,
        """\
        for o in session.scalars(select(Order)):
            print(o.customer)
            def helper():
                import o
                o = 1
            class Inner:
                o = None
        """,
    ) == ["Order.customer"]


def test_the_line_of_a_finding_is_the_line_ast_counts(models: lint.Models) -> None:
    # str.splitlines would also split at the form feed and the line separator
    source = HEADER + (
        "# a line separator: \u2028\n"
        "for o in session.scalars(select(Order)):\n"
        "    x = '\x0c'; print('ż', o.customer)\n"
    )
    (finding,) = lint.lint_source(source, "app.py", models)
    assert finding.column == len("    x = '\x0c'; print('ż', o.") + 1


def test_a_select_not_from_sqlalchemy(models: lint.Models) -> None:
    source = (
        f"from {MODULE} import Order\n"
        "from app.queries import select\n"
        "for o in session.scalars(select(Order)):\n    o.customer\n"
    )
    assert lint.lint_source(source, "app.py", models) == []


def test_sarif_fingerprints_differ_per_loop(models: lint.Models) -> None:
    source = HEADER + textwrap.dedent(
        """
        class A:
            def f(self, session):
                for o in session.scalars(select(Order)):
                    o.customer
                for o in session.scalars(select(Order)):
                    o.customer
        """
    )
    findings = lint.lint_source(source, "app.py", models)
    assert [f.function for f in findings] == ["A.f", "A.f"]
    doc = lint.to_sarif(lint.Report(findings, 1))
    prints = [
        r["partialFingerprints"]["queryguardIdentity/v1"]
        for r in doc["runs"][0]["results"]
    ]
    assert len(set(prints)) == 2


def test_flask_sqlalchemy_db_select(models: lint.Models) -> None:
    source = (
        f"from {MODULE} import Order\n"
        "from flask_sqlalchemy import SQLAlchemy\n"
        "db = SQLAlchemy()\n"
        "def f():\n"
        "    for o in db.session.scalars(db.select(Order)).all():\n"
        "        o.customer\n"
        "    for o in db.session.scalars(other.select(Order)):\n"
        "        o.items\n"
    )
    found_ = lint.lint_source(source, "app.py", models)
    assert [f.relationship for f in found_] == ["Order.customer"]


LOOP = "\ndef f(session):\n    for o in session.scalars(select(Order)):\n        o.customer\n"


@pytest.mark.parametrize(
    "data",
    [
        b"\xef\xbb\xbf" + (HEADER + LOOP).encode(),  # a byte order mark
        f"# -*- coding: latin-1 -*-\n{HEADER}x = 'caf\xe9'\n{LOOP}".encode("latin-1"),
    ],
    ids=["bom", "coding-cookie"],
)
def test_a_file_python_reads_is_read(
    project: Path, capsys: pytest.CaptureFixture[str], data: bytes
) -> None:
    # Python honours the BOM and the PEP 263 declaration; both were skipped
    (project / "other.py").write_bytes(data)
    assert lint.main(["--models", MODULE, "other.py"]) == 1
    out, err = capsys.readouterr()
    assert "Order.customer is lazy-loaded" in out
    assert err == ""


def test_a_file_given_twice_is_checked_once(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # "app" and "app/orders.py": one finding, not the same one twice
    assert lint.main(["--models", MODULE, "app", "app/orders.py", "./app"]) == 1
    assert capsys.readouterr().out.endswith("1 finding in 3 files\n")


def test_an_output_file_that_cannot_be_written_is_an_error(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert lint.main(["--models", MODULE, "--output", "app", "app/ok.py"]) == 2
    assert "cannot write app" in capsys.readouterr().err


# --- shapes from the lint's accuracy measurement (tests/corpus/lint_accuracy.py) ---


@pytest.mark.parametrize(
    "code",
    [
        # pytest-queryguard's ignore() around the reads (clean_94)
        """
        from pytest_queryguard import ignore
        def f(session):
            with ignore("relationship-load", reason="nightly"):
                return [o.customer.name for o in session.scalars(select(Order))]
        """,
        """
        import pytest_queryguard as qg
        def f(session):
            for o in session.scalars(select(Order)):
                with qg.ignore("*"):
                    print(o.customer.name)
        """,
        """
        from pytest_queryguard import ignore
        @ignore("relationship-*")
        def f(session):
            for o in session.scalars(select(Order)):
                print(o.customer.name)
        """,
        # ignore() for the relationship's label, with or without the kind
        """
        from pytest_queryguard import ignore
        def f(session):
            with ignore("relationship-load", label="Order.customer"):
                return [o.customer.name for o in session.scalars(select(Order))]
        """,
        """
        from pytest_queryguard import ignore
        def f(session):
            with ignore(label=["Order.items", "Order.cust*"]):
                return [o.customer.name for o in session.scalars(select(Order))]
        """,
        """
        from pytest_queryguard import ignore
        def f(session, labels):
            with ignore("relationship-load", label=labels):
                return [o.customer.name for o in session.scalars(select(Order))]
        """,
        # the relationship was set or refreshed per object first (bug_119, bug_121)
        """
        def f(session):
            orders = session.scalars(select(Order)).all()
            for order in orders:
                session.refresh(order, ["items"])
            return [len(o.items) for o in orders]
        """,
        """
        from sqlalchemy.orm.attributes import set_committed_value
        def attach(session, order):
            set_committed_value(order, "items", [])
        def f(session):
            orders = session.scalars(select(Order)).all()
            for order in orders:
                attach(session, order)
            return [len(o.items) for o in orders]
        """,
        """
        def f(session):
            orders = session.scalars(select(Order)).all()
            for order in orders:
                session.refresh(order, attribute_names=["items"])
            return [len(o.items) for o in orders]
        """,
        """
        def f(session):
            for o in session.scalars(select(Order)):
                session.refresh(o, ["items"])
                print(len(o.items))
        """,
        # an earlier query of the same rows loaded it (clean_127)
        """
        def f(session):
            mine = Order.id < 5
            first = session.scalars(
                select(Order).where(mine).options(selectinload(Order.items))
            ).all()
            later = session.scalars(select(Order).where(mine, Order.id > 1)).all()
            return [len(o.items) for o in later], first
        """,
        """
        def f(session):
            first = session.scalars(select(Order).options(selectinload(Order.items))).all()
            return [len(o.items) for o in session.scalars(select(Order).limit(3))]
        """,
    ],
)
def test_reads_that_do_not_load_per_row(models: lint.Models, code: str) -> None:
    assert found(models, code) == []


@pytest.mark.parametrize(
    "code",
    [
        # ignore() of another kind, or not pytest-queryguard's
        """
        from pytest_queryguard import ignore
        def f(session):
            with ignore("repeated-statement"):
                return [o.customer.name for o in session.scalars(select(Order))]
        """,
        """
        from pytest_queryguard import ignore
        def f(session):
            with ignore("relationship-load", label="Order.items"):
                return [o.customer.name for o in session.scalars(select(Order))]
        """,
        """
        from pytest_queryguard import ignore
        def f(session):
            with ignore("repeated-statement", label="Order.customer"):
                return [o.customer.name for o in session.scalars(select(Order))]
        """,
        """
        from pytest_queryguard import ignore
        def f(session, opts):
            with ignore("repeated-statement", **opts):
                return [o.customer.name for o in session.scalars(select(Order))]
        """,
        """
        from pytest_queryguard import ignore
        def f(session):
            with ignore(label=None):
                return [o.customer.name for o in session.scalars(select(Order))]
        """,
        """
        from contextlib import suppress as ignore
        def f(session):
            with ignore("relationship-load"):
                return [o.customer.name for o in session.scalars(select(Order))]
        """,
        # one read inside the block, one outside
        """
        from pytest_queryguard import ignore
        def f(session):
            for o in session.scalars(select(Order)):
                print(o.customer.name)
                with ignore("relationship-load"):
                    print(o.customer.id)
        """,
        # a refresh of other objects, of another relationship, of one object
        """
        def f(session, others):
            orders = session.scalars(select(Order)).all()
            for other in others:
                session.refresh(other, ["customer"])
            session.refresh(orders[0], ["customer"])
            for order in orders:
                session.refresh(order, ["items"])
            return [o.customer.name for o in orders]
        """,
        # refreshed after the loop that reads it
        """
        def f(session):
            orders = session.scalars(select(Order)).all()
            sizes = [len(o.items) for o in orders]
            for order in orders:
                session.refresh(order, ["items"])
        """,
        # the earlier query has fewer filters, a limit, or no option for it
        """
        def f(session):
            first = session.scalars(
                select(Order).where(Order.id < 5).options(selectinload(Order.items))
            ).all()
            return [len(o.items) for o in session.scalars(select(Order))]
        """,
        """
        def f(session):
            first = session.scalars(
                select(Order).limit(5).options(selectinload(Order.items))
            ).all()
            return [len(o.items) for o in session.scalars(select(Order))]
        """,
        """
        def f(session):
            first = session.scalars(
                select(Order).options(selectinload(Order.customer))
            ).all()
            return [len(o.items) for o in session.scalars(select(Order))]
        """,
        # review: what drops or never had the earlier query's objects
        """
        def f(session):
            first = session.scalars(select(Order).options(selectinload(Order.items))).all()
            session.commit()
            return [len(o.items) for o in session.scalars(select(Order))]
        """,
        """
        def f(session):
            first = session.scalars(select(Order).options(selectinload(Order.items))).all()
            session.expire_all()
            return [len(o.items) for o in session.scalars(select(Order))]
        """,
        """
        def f(engine):
            from sqlalchemy.orm import Session
            with Session(engine) as session:
                first = session.scalars(
                    select(Order).options(selectinload(Order.items))
                ).all()
            with Session(engine) as session:
                return [len(o.items) for o in session.scalars(select(Order))]
        """,
        """
        def f(session):
            session.scalars(select(Order).options(selectinload(Order.items))).all()
            return [len(o.items) for o in session.scalars(select(Order))]
        """,
        """
        def f(session, x):
            if x:
                first = session.scalars(
                    select(Order).options(selectinload(Order.items))
                ).all()
            return [len(o.items) for o in session.scalars(select(Order))]
        """,
        """
        def f(session, cid):
            first = session.scalars(
                select(Order).where(Order.id == cid).options(selectinload(Order.items))
            ).all()
            cid = 2
            return [len(o.items) for o in session.scalars(select(Order).where(Order.id == cid))]
        """,
        # review: a refresh after the read, a call that only names it
        """
        def f(session):
            for o in session.scalars(select(Order)).all():
                print(o.customer)
                session.refresh(o, ["customer"])
        """,
        """
        def f(session, log):
            rows = session.scalars(select(Order)).all()
            for o in rows:
                log.info("customer", o)
                print(o.customer)
        """,
    ],
)
def test_reads_that_still_load_per_row(models: lint.Models, code: str) -> None:
    assert found(models, code) != []


def test_a_statement_built_over_several_assignments(models: lint.Models) -> None:
    code = """
    def f(session, name):
        stmt = select(Customer)
        if name:
            stmt = stmt.where(Customer.name == name)
        stmt = stmt.options(selectinload(Customer.orders))
        for customer in session.scalars(stmt):
            customer.address
            for order in customer.orders:
                order.items
    """
    assert found(models, code) == ["Customer.address", "Order.items"]


@pytest.mark.parametrize(
    "code",
    [
        # an option added in a branch counts as if it always were there
        """
        def f(session, eager):
            stmt = select(Customer)
            if eager:
                stmt = stmt.options(selectinload(Customer.orders))
            for customer in session.scalars(stmt):
                customer.orders
        """,
        # anything but stmt = stmt.method(...): not followed
        """
        def f(session, other):
            stmt = select(Customer)
            stmt = other(stmt)
            for customer in session.scalars(stmt):
                customer.orders
        """,
        """
        def f(session, other):
            stmt = select(Customer)
            stmt = other.where(Customer.id > 1)
            for customer in session.scalars(stmt):
                customer.orders
        """,
        """
        def f(session, other):
            stmt = select(Customer)
            stmt += 1
            for customer in session.scalars(stmt):
                customer.orders
        """,
        """
        def f(session, other):
            stmt = select(Customer)
            for stmt in other:
                pass
            for customer in session.scalars(stmt):
                customer.orders
        """,
        # assigned again after the loop
        """
        def f(session):
            stmt = select(Customer)
            for customer in session.scalars(stmt):
                customer.orders
            stmt = stmt.where(Customer.id > 1)
        """,
        # two starting points
        """
        def f(session, flag):
            stmt = select(Customer)
            if flag:
                stmt = select(Order)
            for customer in session.scalars(stmt):
                customer.orders
        """,
    ],
)
def test_statements_over_several_assignments_not_followed(
    models: lint.Models, code: str
) -> None:
    assert found(models, code) == []


@pytest.mark.parametrize(
    "code",
    [
        """
        from sqlalchemy.orm import aliased
        def f(session):
            o2 = aliased(Order)
            for o in session.scalars(select(o2).where(o2.id > 1)):
                o.customer
        """,
        """
        from sqlalchemy.orm import aliased
        for o in session.scalars(select(aliased(Order, name="o2"))):
            o.customer
        """,
        """
        from sqlalchemy.orm import with_polymorphic
        def f(session):
            poly = with_polymorphic(Order, "*")
            for o in session.scalars(select(poly)):
                o.customer
        """,
    ],
)
def test_aliased_entities(models: lint.Models, code: str) -> None:
    assert found(models, code) == ["Order.customer"]


def test_an_aliased_entity_with_its_option(models: lint.Models) -> None:
    code = """
    from sqlalchemy.orm import aliased
    def f(session):
        o2 = aliased(Order)
        for o in session.scalars(select(o2).options(joinedload(o2.customer))):
            o.customer
    """
    assert found(models, code) == []


def test_a_lazy_immediate_mapping_is_a_query_per_row(models: lint.Models) -> None:
    # lazy="immediate" runs the same SELECT per object as a lazy load (bug_108)
    code = """
    for order in session.scalars(select(Order)):
        order.shipments
    for order in session.scalars(select(Order).options(selectinload(Order.shipments))):
        order.shipments
    """
    assert found(models, code) == ["Order.shipments"]


def test_an_association_proxy_reads_its_relationship(models: lint.Models) -> None:
    # bug_100: the proxy loads the collection it goes through
    code = """
    for c in session.scalars(select(Customer)):
        list(c.order_ids)
    for c in session.scalars(select(Customer).options(selectinload(Customer.orders))):
        list(c.order_ids)
    """
    assert found(models, code) == ["Customer.orders"]
