"""Mapped classes of one name in different modules (``shop.Order``,
``billing.Order``): the advice never names the one the code did not mean."""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.pool import StaticPool

from pytest_queryguard import QueryLog, fixpatch, record_queries
from pytest_queryguard.detectors import RelationshipFinding, detect
from pytest_queryguard.messages import make_finding

# the tests run the N+1s they ask about
pytestmark = pytest.mark.allow_nplusone

BASE = """
from sqlalchemy import ForeignKey, func
from sqlalchemy.orm import (
    DeclarativeBase, Mapped, mapped_column, relationship
)

class Base(DeclarativeBase):
    pass
"""
SHOP = """
from sqlalchemy import ForeignKey, func
from sqlalchemy.orm import Mapped, mapped_column, relationship
from {package}.base import Base

class Item(Base):
    __tablename__ = "sn_item"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("sn_order.id"))
    maker_id: Mapped[int] = mapped_column(ForeignKey("sn_maker.id"))
    maker: Mapped["Maker"] = relationship("Maker")

class Maker(Base):
    __tablename__ = "sn_maker"
    id: Mapped[int] = mapped_column(primary_key=True)

class Order(Base):
    __tablename__ = "sn_order"
    id: Mapped[int] = mapped_column(primary_key=True)
    items: Mapped[list[Item]] = relationship(Item)
    invoices: Mapped[list["Invoice"]] = relationship("Invoice")

class Invoice(Base):
    __tablename__ = "sn_invoice"
    id: Mapped[int] = mapped_column(primary_key=True)
    shop_order_id: Mapped[int] = mapped_column(ForeignKey("sn_order.id"))
    order_id: Mapped[int] = mapped_column(ForeignKey("sn_paid_order.id"))
    order: Mapped["object"] = relationship("{package}.billing.Order")

class Person(Base):
    __tablename__ = "sn_person"
    __mapper_args__ = {{"polymorphic_on": "type", "polymorphic_identity": "person"}}
    id: Mapped[int] = mapped_column(primary_key=True)
    type: Mapped[str]

class Engineer(Person):
    __mapper_args__ = {{"polymorphic_identity": "engineer"}}
    note: Mapped[str | None]
    changed: Mapped[int | None] = mapped_column(server_onupdate=func.now())
"""
BILLING = """
from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship
from {package}.base import Base
from {package} import shop

class Line(Base):
    __tablename__ = "sn_line"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("sn_paid_order.id"))

class Order(Base):
    __tablename__ = "sn_paid_order"
    id: Mapped[int] = mapped_column(primary_key=True)
    lines: Mapped[list[Line]] = relationship(Line)

class Item(Base):
    __tablename__ = "sn_paid_item"
    number: Mapped[int] = mapped_column(primary_key=True)
    maker_id: Mapped[int] = mapped_column(ForeignKey("sn_maker.id"))
    maker: Mapped[shop.Maker] = relationship(shop.Maker)

class Engineer(Base):
    __tablename__ = "sn_paid_engineer"
    id: Mapped[int] = mapped_column(primary_key=True)

class Person(shop.Person):
    __mapper_args__ = {{"polymorphic_identity": "paid"}}
    salary: Mapped[int | None]
    paid_maker_id: Mapped[int | None] = mapped_column(ForeignKey("sn_maker.id"))
    maker: Mapped[shop.Maker | None] = relationship(shop.Maker)
"""
VIEWS = """
from sqlalchemy import select
from {package}.shop import Order
from {package}.{items} import Item, Maker

def makers(session):
    found = []
    for order in session.scalars(select(Order)):
        for item in order.items:
            found.append(item.maker.id)
    return found
"""


class App:
    def __init__(self, root: Path, package: str) -> None:
        self.root, self.package = root, package
        self.write("base", BASE)
        self.write("shop", SHOP)
        self.write("billing", BILLING)
        self.base = self.load("base")
        self.shop = self.load("shop")
        self.billing = self.load("billing")
        self.engine = create_engine("sqlite://", poolclass=StaticPool)
        self.base.Base.metadata.create_all(self.engine)

    def write(self, name: str, code: str, **names: str) -> Path:
        path = self.root / self.package / f"{name}.py"
        path.parent.mkdir(exist_ok=True)
        path.write_text(code.format(package=self.package, **names).lstrip())
        return path

    def load(self, name: str) -> ModuleType:
        __import__(f"{self.package}.{name}")
        return sys.modules[f"{self.package}.{name}"]


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[App]:
    monkeypatch.syspath_prepend(tmp_path)
    package = f"sn_app_{time.monotonic_ns()}"
    made = App(tmp_path, package)
    yield made
    made.engine.dispose()
    made.base.Base.registry.dispose()
    for name in [n for n in sys.modules if n.split(".")[0] == package]:
        del sys.modules[name]


def _findings(log: QueryLog) -> list[Any]:
    return detect(
        log._collector,
        relationship_threshold=2,
        repeat_threshold=99,
        column_load_threshold=5,
    )


def test_a_chain_through_two_classes_of_one_name_is_not_written_as_one(
    app: App,
) -> None:
    shop, billing = app.shop, app.billing
    with Session(app.engine) as session:
        for _ in range(3):
            invoice = shop.Invoice(order=billing.Order(lines=[billing.Line()]))
            session.add(shop.Order(invoices=[invoice]))
        session.commit()
    query = select(shop.Order).options(
        selectinload(shop.Order.invoices).selectinload(shop.Invoice.order)
    )
    with Session(app.engine) as session, record_queries() as log:
        for order in session.scalars(query):
            for invoice in order.invoices:
                assert len(invoice.order.lines) == 1
    (found,) = _findings(log)
    message = make_finding(found).message
    # Order.lines is billing's: no option for it fits behind shop's Order
    assert "Order.invoices" not in message
    assert "select(Order).options(selectinload(Order.lines))" in message


@pytest.mark.parametrize(("items", "patched"), [("shop", True), ("billing", False)])
def test_no_patch_with_another_class_of_that_name(
    app: App, items: str, patched: bool
) -> None:
    shop = app.shop
    with Session(app.engine) as session:
        for _ in range(3):
            session.add(shop.Order(items=[shop.Item(maker=shop.Maker())]))
        session.commit()
    code = VIEWS if items == "shop" else VIEWS.replace("Item, Maker", "Item")
    path = app.write("views", code, items=items)
    views = app.load("views")
    with Session(app.engine) as session, record_queries() as log:
        assert len(views.makers(session)) == 3
    (found,) = (f for f in _findings(log) if f.relationship == "Item.maker")
    fix = fixpatch.make(found, app.root, time.time() + 1)
    assert (fix is not None) is patched
    if fix is not None:
        assert "selectinload(Order.items).joinedload(Item.maker)" in fix.diff
    assert path.exists()


def test_a_subclass_with_the_name_of_its_base_is_not_loaded_from_itself(
    app: App,
) -> None:
    billing, shop = app.billing, app.shop
    with Session(app.engine) as session:
        session.add_all(billing.Person(salary=n, maker=shop.Maker()) for n in range(6))
        session.commit()
    with Session(app.engine) as session, record_queries() as log:
        for person in session.scalars(select(shop.Person)):
            assert person.salary is not None
    (found,) = _findings(log)
    message = make_finding(found).message
    assert "[Person]" not in message
    assert "load the subclass columns with the query" in message
    with Session(app.engine) as session, record_queries() as log:
        for person in session.scalars(select(shop.Person)):
            assert person.maker is not None
    (found,) = (f for f in _findings(log) if isinstance(f, RelationshipFinding))
    assert "[Person]" not in make_finding(found).message


def test_eager_defaults_is_not_suggested_on_a_class_that_is_no_base(app: App) -> None:
    shop, billing = app.shop, app.billing
    with Session(app.engine) as session:
        session.add_all(shop.Engineer() for _ in range(6))
        session.add(billing.Engineer())
        session.commit()
        engineers = session.scalars(select(shop.Engineer)).all()
        session.scalars(select(billing.Engineer)).all()
        with record_queries() as log:
            for engineer in engineers:
                engineer.note = "new"
                session.flush()
                assert engineer.changed is None or engineer.changed
    (found,) = _findings(log)
    message = make_finding(found).message
    assert "eager_defaults" in message
    assert "on Engineer" not in message
    assert "on its base class" in message


def test_a_refresh_of_two_classes_of_one_name_names_no_key(app: App) -> None:
    shop, billing = app.shop, app.billing
    with Session(app.engine) as session:
        order = shop.Order()
        maker = shop.Maker()
        session.add_all([order, maker])
        session.flush()
        items = [shop.Item(order_id=order.id, maker=maker) for _ in range(3)]
        items += [billing.Item(maker=maker) for _ in range(3)]
        session.add_all(items)
        session.commit()
    with Session(app.engine) as session:
        items = [*session.scalars(select(shop.Item))]
        items += session.scalars(select(billing.Item))
        with record_queries() as log:
            for item in items:
                session.refresh(item)
    (found,) = _findings(log)
    message = make_finding(found).message
    assert ".in_(ids)" not in message
    assert "populate_existing=True" in message
