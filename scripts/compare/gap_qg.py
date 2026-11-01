import gc, sys, time
sys.path.insert(0, "/tmp/claude-1000/qgbench/scripts")
import bench_micro as bm
from pytest_queryguard import collector, listeners
N, B = 2000, 9
engine, table = bm.database()
listeners.install()
loops = {"core": lambda: bm.core_loop(engine, table, N), "orm": lambda: bm.orm_loop(engine, N), "lazy": lambda: bm.lazy_loop(engine, N)}
def block(loop, mode):
    c = collector.QueryCollector()
    if mode != "inactive": collector.push(c)
    if mode == "error": listeners.swap_error(RuntimeError("x"))
    if mode == "nogc": gc.disable()
    gc.collect(); t = time.perf_counter(); loop(); el = time.perf_counter() - t
    gc.enable()
    if mode == "error": listeners.swap_error(None)
    if mode != "inactive": collector.pop(c)
    return el / N * 1e6
modes = ["error", "inactive", "full", "nogc"]
res = {m: {k: [] for k in loops} for m in modes}
for b in range(B):
    for m in (modes if b % 2 else modes[::-1]):
        for k, l in loops.items(): res[m][k].append(block(l, m))
for k in loops:
    print(k, "  ".join(f"{m}={min(res[m][k]):.1f}" for m in modes))
