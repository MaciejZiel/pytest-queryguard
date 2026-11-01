"""Bytes retained by one test's collector, per statement (tracemalloc)."""
import gc, sys, tracemalloc
sys.path.insert(0, "/tmp/claude-1000/qgbench/scripts")
import bench_micro as bm
tool = sys.argv[1]
N = 5000
engine, table = bm.database()
start, stop = bm.setup(tool)
loops = {"core": lambda: bm.core_loop(engine, table, N), "orm": lambda: bm.orm_loop(engine, N), "lazy": lambda: bm.lazy_loop(engine, N)}
import importlib
for name, loop in loops.items():
    start(); loop(); stop()
    gc.collect(); tracemalloc.start(); base = tracemalloc.get_traced_memory()[0]
    start(); loop(); stop()
    gc.collect(); held = tracemalloc.get_traced_memory()[0] - base
    tracemalloc.stop()
    print(f"{tool:<11}{name:<6}{held / N:8.0f} B/stmt retained by the recorder (until the test ends)")
