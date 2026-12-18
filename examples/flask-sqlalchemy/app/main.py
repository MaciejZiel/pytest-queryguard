from flask import Flask
from sqlalchemy.orm import selectinload

from app.models import Customer, Order, db

app = Flask(__name__)
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite://"
db.init_app(app)

with app.app_context():
    db.create_all()
    db.session.add_all(Customer(id=i, name=f"customer {i}") for i in range(1, 6))
    db.session.add_all(Order(id=i, customer_id=i) for i in range(1, 6))
    db.session.commit()


@app.get("/orders")
def list_orders() -> list[str]:
    orders = db.session.scalars(db.select(Order)).all()
    names = []
    for order in orders:
        names.append(order.customer.name)
    return names


@app.get("/orders-fixed")
def list_orders_fixed() -> list[str]:
    stmt = db.select(Order).options(selectinload(Order.customer))
    orders = db.session.scalars(stmt).all()
    return [order.customer.name for order in orders]
