"""Interleave bench_micro.py children across tools; print median and spread.

python drive_micro.py ROUNDS STATEMENTS BLOCKS tool=python[:PYTHONPATH] ...
Per process the fastest block is taken; across processes: median, min, max.
"""

import json
import os
import statistics
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent
rounds, n, blocks = int(sys.argv[1]), sys.argv[2], sys.argv[3]
tools = []
for spec in sys.argv[4:]:
    name, rest = spec.split("=", 1)
    py, _, pp = rest.partition(":")
    tool = name.split("@")[0]
    tools.append((name, tool, py, pp))
res = {name: {} for name, *_ in tools}
for r in range(rounds):
    order = tools if r % 2 == 0 else list(reversed(tools))
    for name, tool, py, pp in order:
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        if pp:
            env["PYTHONPATH"] = pp
        p = subprocess.run(
            ["taskset", "-c", "3", py, *(["-I"] if not pp else []), str(HERE / "bench_micro.py"), tool, n, blocks],
            capture_output=True, text=True, env=env, cwd="/tmp",
        )
        if p.returncode:
            sys.exit(f"{name} failed: {p.stderr[-2000:]}")
        for loop, ts in json.loads(p.stdout).items():
            res[name].setdefault(loop, []).append(min(ts))
    print(f"round {r + 1}/{rounds} done", file=sys.stderr, flush=True)
base = res[tools[0][0]]
print(f"us/statement; per process fastest of {blocks} blocks; median [min-max] over {rounds} processes")
for loop in base:
    b = statistics.median(base[loop])
    print(f"-- {loop}")
    for name, *_ in tools:
        xs = res[name][loop]
        m = statistics.median(xs)
        print(f"  {name:<22}{m:8.2f} [{min(xs):6.2f}-{max(xs):6.2f}]  added {m - b:+7.2f} us ({(m - b) / b:+.0%})")
print(json.dumps(res))
