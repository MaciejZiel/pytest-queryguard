"""In-place perf_counter accounting of queryguard's listeners and their parts."""

import functools
import sys
import time

sys.path.insert(0, "/tmp/claude-1000/qgbench/scripts")
import bench_micro as bm  # noqa: E402

from pytest_queryguard import collector, listeners  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 3000
acc = {}
pc = time.perf_counter


def wrap(mod, name):
    fn = getattr(mod, name)
    slot = acc.setdefault(name, [0.0, 0])

    @functools.wraps(fn)
    def w(*a, **k):
        t = pc()
        try:
            return fn(*a, **k)
        finally:
            slot[0] += pc() - t
            slot[1] += 1

    setattr(mod, name, w)


# Calibrate wrapper cost on a trivial function.
def _nop():
    return None


class M:
    nop = staticmethod(_nop)


wrap(M, "nop")
for _ in range(200000):
    M.nop()
cal = acc.pop("nop")
per_wrap = cal[0] / cal[1]

OUTER = ["_on_orm_execute", "_on_cursor_execute", "_on_timing_after", "_on_after_begin", "_on_after_flush"]
INNER = ["find_callsite", "_is_column_load", "_is_refresh_eager_load", "_inside_begin", "_has_pending",
         "_take_pending", "_is_write", "_is_read", "scope_of_connection", "scope_of_session", "find_flush",
         "_set_pending", "StatementEvent", "RelationshipLoadEvent"]
for n in OUTER + INNER:
    wrap(listeners, n)
listeners.install()
engine, table = bm.database()
loops = {
    "core": lambda: bm.core_loop(engine, table, N),
    "orm": lambda: bm.orm_loop(engine, N),
    "lazy": lambda: bm.lazy_loop(engine, N),
}
print(f"wrapper self-cost {per_wrap * 1e6:.3f} us/call (subtracted from each line)")
for name, loop in loops.items():
    c = collector.QueryCollector()
    collector.push(c); loop(); collector.pop(c)  # warm
    for v in acc.values():
        v[0], v[1] = 0.0, 0
    c = collector.QueryCollector()
    collector.push(c)
    loop()
    collector.pop(c)
    stmts = c.statement_count
    print(f"== {name}: {stmts} statements")
    rows = sorted(((v[0] - v[1] * per_wrap) / stmts * 1e6, v[1] / stmts, k) for k, v in acc.items() if v[1])
    for us, calls, k in reversed(rows):
        tag = "LISTENER" if k in OUTER else "  part"
        print(f"   {tag} {k:<24}{us:7.2f} us/stmt  ({calls:.2f} calls/stmt)")
