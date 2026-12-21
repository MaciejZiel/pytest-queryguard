# Django N+1 Example

Demonstrates how `pytest-queryguard` detects Django N+1 queries and how
`select_related()` fixes them.

Run from this directory:

```bash
pytest -q tests/test_orders.py
pytest -q tests/test_orders_fixed.py
```

Expected finding:

- `Book.author was lazy-loaded 5 times`
- `first at app/catalog.py:6 in list_books`
