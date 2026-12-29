# Examples

Small projects you can run. Each one has a test that fails on purpose and a
test that passes after the fix, so you can see a finding and its cure.

| Directory | Shows |
|---|---|
| [sync-n-plus-one](sync-n-plus-one) | Sync SQLAlchemy: a lazy-load N+1, a loop of `session.get()` and a query budget |
| [async-fastapi](async-fastapi) | An async FastAPI endpoint with an N+1, tested through `TestClient` |
| [flask-sqlalchemy](flask-sqlalchemy) | A Flask-SQLAlchemy route with an N+1, tested through Flask's `test_client()` |
| [django](django) | Django ORM: a relationship N+1 detected and fixed with `select_related()` |
| [fastapi-dependency-override](fastapi-dependency-override) | FastAPI sessions replaced with `dependency_overrides`; `TestClient` and `httpx.AsyncClient` tests |
| [postgres-missing-index](postgres-missing-index) | The missing-index check on PostgreSQL, with a `compose.yaml` |
| [sqlite-index-check](sqlite-index-check) | The missing-index check on SQLite, no server needed |
| [baseline-sarif](baseline-sarif) | A baseline for existing findings, and a SARIF file |
| [in-app](in-app) | The in-application mode in a FastAPI and a Flask app; `python demo.py` prints the reports and the panel's JSON |
| [action-sample](action-sample) | A project the GitHub Action is tested on in CI |

Run one from its own directory, with pytest-queryguard installed from this
repository or from PyPI (the example's README lists what else it needs):

```console
$ pip install ../..            # or: pip install pytest-queryguard
$ pytest tests/test_orders.py        # fails: the finding
$ pytest tests/test_orders_fixed.py  # passes: the fix
```

Every example is run by `tests/test_examples.py` in CI, which checks that the
`test_orders.py` style files fail with the expected message and that the
`_fixed` files pass. The PostgreSQL example is skipped when `QUERYGUARD_PG_URL`
is not set.
