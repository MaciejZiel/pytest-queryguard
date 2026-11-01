"""Where queryguard's per-statement time goes.

1. cProfile of the core/orm/lazy loops with the plugin on (tottime of plugin fns).
2. Ablation: replace one component at a time with a cheap stand-in and time the
   loops interleaved (fastest of BLOCKS), so each delta is the component's
   real cost without profiler inflation.
3. Per-test cost of detect() on a collector of a typical test.
"""

import cProfile
import gc
import pstats
import sys
import time
import tracemalloc

sys.path.insert(0, "/tmp/claude-1000/qgbench/scripts")
import bench_micro as bm  # noqa: E402

from pytest_queryguard import callsite, collector, listeners  # noqa: E402
from pytest_queryguard.collector import QueryCollector, pop, push  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 2000
BLOCKS = int(sys.argv[2]) if len(sys.argv) > 2 else 7
what = sys.argv[3] if len(sys.argv) > 3 else "all"

engine, table = bm.database()
listeners.install()
loops = {
    "core": lambda: bm.core_loop(engine, table, N),
    "orm": lambda: bm.orm_loop(engine, N),
    "lazy": lambda: bm.lazy_loop(engine, N),
}


def timed(loop):
    c = QueryCollector()
    push(c)
    gc.collect()
    t = time.perf_counter()
    loop()
    el = time.perf_counter() - t
    pop(c)
    return el / N * 1e6


for loop in loops.values():
    timed(loop)

if what in ("all", "profile"):
    for name, loop in loops.items():
        c = QueryCollector()
        push(c)
        pr = cProfile.Profile()
        pr.enable()
        loop()
        pr.disable()
        pop(c)
        st = pstats.Stats(pr)
        total = st.total_tt
        rows = []
        for (fn, line, func), (cc, nc, tt, ct, callers) in st.stats.items():
            if "pytest_queryguard" in fn:
                rows.append((tt, ct, nc, f"{fn.split('pytest_queryguard/')[-1]}:{func}"))
        rows.sort(reverse=True)
        own = sum(r[0] for r in rows)
        print(f"== cProfile {name}: total {total / N * 1e6:.1f} us/stmt (inflated), plugin own {own / N * 1e6:.2f} us/stmt")
        for tt, ct, nc, label in rows[:12]:
            print(f"   {label:<55} tottime {tt / N * 1e6:6.2f}  cumtime {ct / N * 1e6:6.2f} us/stmt  calls/stmt {nc / N:.2f}")

if what in ("all", "ablate"):
    import itertools

    site = callsite.CallSite(filename="x.py", lineno=1, function="f")
    orig = {
        "find_callsite": listeners.find_callsite,
        "find_flush": listeners.find_flush,
        "_has_pending": listeners._has_pending,
        "_is_write": listeners._is_write,
        "scope_of_connection": listeners.scope_of_connection,
        "_inside_begin": listeners._inside_begin,
        "_set_pending": listeners._set_pending,
        "StatementEvent": listeners.StatementEvent,
    }

    class FakeStmt:
        __slots__ = ("duration",)

        def __init__(self, *a, **k):
            self.duration = None

    stubs = {
        "find_callsite": lambda: site,
        "find_flush": lambda: None,
        "_has_pending": lambda conn: False,
        "_is_write": lambda s: False,
        "scope_of_connection": lambda conn: 1,
        "_inside_begin": lambda: False,
        "_set_pending": lambda *a, **k: None,
        "StatementEvent": FakeStmt,
    }
    variants = ["base", *stubs, "timing_listener_off", "all_listeners_off"]
    res = {v: {k: [] for k in loops} for v in variants}
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    for b in range(BLOCKS):
        for v in (variants if b % 2 == 0 else variants[::-1]):
            if v in stubs:
                setattr(listeners, v, stubs[v])
            if v == "timing_listener_off":
                event.remove(Engine, "after_cursor_execute", listeners._on_timing_after)
            for name, loop in loops.items():
                if v == "all_listeners_off":
                    res[v][name].append(None)
                    continue
                res[v][name].append(timed(loop))
            if v in stubs:
                setattr(listeners, v, orig[v])
            if v == "timing_listener_off":
                event.listen(Engine, "after_cursor_execute", listeners._on_timing_after)
    print("== ablation (us/stmt saved when the component is stubbed; fastest of", BLOCKS, "blocks)")
    for name in loops:
        base = min(res["base"][name])
        print(f"  {name}: base {base:.2f}")
        for v in variants[1:-1]:
            m = min(res[v][name])
            print(f"     {v:<22} {base - m:+6.2f}")

if what in ("all", "memory"):
    for name, loop in loops.items():
        c = QueryCollector()
        gc.collect()
        tracemalloc.start()
        push(c)
        loop()
        pop(c)
        snap = tracemalloc.take_snapshot()
        tracemalloc.stop()
        retained = sum(s.size for s in snap.statistics("filename") if "pytest_queryguard" in str(s.traceback))
        print(f"== memory {name}: {len(c.statements)} statements, plugin-allocated retained {retained / max(1, len(c.statements)):.0f} B/stmt")
        top = snap.statistics("lineno")
        for s in [s for s in top if "pytest_queryguard" in str(s.traceback)][:4]:
            print("    ", s)
