# Flask-SQLAlchemy: N+1 in a Flask route

```console
$ pip install pytest-queryguard flask flask-sqlalchemy
$ pytest tests/test_orders.py
```

`tests/test_orders.py` calls `/orders` through Flask's `test_client()` and
reads `order.customer.name` for each order, triggering a lazy-load N+1 on
Flask-SQLAlchemy's session:

```
F                                                                        [100%]
=================================== FAILURES ===================================
_____________________________ test_orders_endpoint _____________________________
queryguard: N+1 detected

  Order.customer was lazy-loaded 5 times
  first at app/main.py:22 in list_orders
    called from tests/test_orders.py:6 in test_orders_endpoint
  parents loaded at app/main.py:19 in list_orders
  kind: relationship-load  label: Order.customer
  docs: https://maciejziel.github.io/pytest-queryguard/how-detection-works.html#relationship-load
  sql: SELECT customer.id, customer.name FROM customer WHERE customer.id = ?
  fix: load it with the parent query, e.g.
       select(Order).options(joinedload(Order.customer))
=========================== short test summary info ============================
FAILED tests/test_orders.py::test_orders_endpoint - Failed: queryguard: N+1 d...
1 failed
```

`/orders-fixed` loads `Order.customer` upfront with `selectinload`:

```console
$ pytest tests/test_orders_fixed.py
.                                                                        [100%]
1 passed
```
