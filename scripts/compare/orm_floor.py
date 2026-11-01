import gc, sys, time
sys.path.insert(0, "/tmp/claude-1000/qgbench/scripts")
import bench_micro as bm
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
N, B = 2000, 9
engine, table = bm.database()
def nop(*a, **k): return None
seen = {}
def peek(conn, cursor, statement, params, context, many):
    lo = context.execution_options.get("_sa_orm_load_options") if context is not None else None
    if lo is not None:
        seen["lazy_from"] = seen.get("lazy_from", 0) + (getattr(lo, "_lazy_loaded_from", None) is not None)
        cs = getattr(getattr(context, "compiled", None), "compile_state", None)
        path = getattr(getattr(cs, "compile_options", None), "_current_path", None)
        seen["path"] = repr(path)[:80]
event.listen(Engine, "before_cursor_execute", peek)
with Session(engine) as s:
    items = s.scalars(bm.select(bm.Item)).all()
    s.expire(items[0], ["children"]); items[0].children
print("cursor event sees:", seen)
event.remove(Engine, "before_cursor_execute", peek)
loops = {"orm": lambda: bm.orm_loop(engine, N), "lazy": lambda: bm.lazy_loop(engine, N)}
def cfg(on):
    (event.listen if on else event.remove)(Session, "do_orm_execute", nop)
res = {m: {k: [] for k in loops} for m in ("cursor_only", "cursor+orm")}
event.listen(Engine, "before_cursor_execute", nop); event.listen(Engine, "after_cursor_execute", nop)
for b in range(B):
    for m in (("cursor_only", "cursor+orm") if b % 2 else ("cursor+orm", "cursor_only")):
        if m == "cursor+orm": cfg(True)
        for k, l in loops.items():
            gc.collect(); t = time.perf_counter(); l(); res[m][k].append((time.perf_counter() - t) / N * 1e6)
        if m == "cursor+orm": cfg(False)
for k in loops:
    a, b_ = min(res["cursor_only"][k]), min(res["cursor+orm"][k])
    print(f"{k}: cursor listeners only {a:.1f}, + empty do_orm_execute {b_:.1f} -> {b_ - a:+.1f} us/stmt")
