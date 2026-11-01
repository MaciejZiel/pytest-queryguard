"""Whole-suite wall/CPU time for each tool, reusing bench_suite.py's suite.

python drive_suite.py ROUNDS TESTS name=python[:PYTHONPATH] ...
name selects the flags: off | queryguard | queryspy | querycount
"""

import importlib.util
import os
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "bench_suite", "/home/maciej-zielinski/Projects/pytest-queryguard_worktrees/perf/scripts/bench_suite.py"
)
bs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bs)

CONFTEST_QC = """
import pytest
def pytest_collection_modifyitems(items):
    for item in items:
        item.add_marker(pytest.mark.no_n_plus_one(threshold=3))
"""
FLAGS = {
    "off": [],
    "queryguard": ["--queryguard-mode=warn"],
    "queryspy": ["--queryspy-strict"],
    "querycount": [],
    "qgoff": ["-p", "no:queryguard"],
    "qgnew": ["--queryguard-mode=warn"],
}

rounds, tests = int(sys.argv[1]), int(sys.argv[2])
tools = []
for s in sys.argv[3:]:
    name, rest = s.split("=", 1)
    py, _, pp = rest.partition(":")
    tools.append((name, name.split("@")[0], py, pp))


def run(tool, py, pp):
    with tempfile.TemporaryDirectory(dir="/tmp/claude-1000") as tmp:
        root = Path(tmp)
        conf = bs.CONFTEST + (CONFTEST_QC if tool == "querycount" else "")
        (root / "conftest.py").write_text(conf)
        (root / "test_suite.py").write_text(bs.TESTS.replace("__N__", str(tests)))
        out = root / "out.txt"
        env = dict(os.environ, QG_BENCH_URL=f"sqlite:///{tmp}/bench.db", QG_BENCH_OUT=str(out))
        env.pop("PYTHONPATH", None)
        if pp:
            env["PYTHONPATH"] = pp
        cmd = ["taskset", "-c", "3", py, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", str(root),
               "--rootdir", str(root), *FLAGS[tool]]
        p = subprocess.run(cmd, env=env, capture_output=True, text=True, cwd=tmp)
        if p.returncode:
            sys.exit(f"{tool} suite failed:\n{p.stdout[-3000:]}{p.stderr[-2000:]}")
        w, c = out.read_text().split()
        return float(w), float(c)


res = {name: [] for name, *_ in tools}
for r in range(rounds):
    order = tools if r % 2 == 0 else list(reversed(tools))
    for name, tool, py, pp in order:
        res[name].append(run(tool, py, pp))
    print(f"round {r + 1}/{rounds}", file=sys.stderr, flush=True)
print(f"{tests} tests, {rounds} interleaved runs; ms/test median [min-max]")
for idx, label in ((0, "wall"), (1, "cpu")):
    base = statistics.median(t[idx] for t in res[tools[0][0]])
    print(f"-- {label}")
    for name, *_ in tools:
        xs = [t[idx] for t in res[name]]
        m = statistics.median(xs)
        print(f"  {name:<22}{m / tests * 1e3:7.2f} [{min(xs) / tests * 1e3:6.2f}-{max(xs) / tests * 1e3:6.2f}]"
              f"  added {(m - base) / tests * 1e3:+6.2f} ms/test ({(m - base) / base:+.1%})")
