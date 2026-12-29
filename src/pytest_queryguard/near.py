"""Loops too short to be reported, for ``--queryguard-report``.

A near miss is what the small-repeat rule would report with a limit of two:
one statement from one line of the application, each time with other
parameters. The rule itself is ``detectors.detect``'s; this module only keeps
its findings over the tests of a run and writes them, a line per place.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .findings import Finding

# The smallest number of runs that can be a loop: queryguard_small_repeat_threshold=2
SMALLEST = 2

_SHOWN = 10

# (file, line, function, label) -> (runs, node id) of the test with the most
Key = tuple[str, int, str, str]
NearMisses = dict[Key, tuple[int, str]]


def add(near: NearMisses, key: Key, count: int, nodeid: str) -> None:
    """Keep the test with the most runs, of equal ones the first by node id."""
    known = near.get(key)
    if known is None or (-count, nodeid) < (-known[0], known[1]):
        near[key] = (count, nodeid)


def add_findings(near: NearMisses, findings: list[Finding], nodeid: str) -> None:
    for finding in findings:
        if finding.file is None or finding.line is None:
            continue
        key = (finding.file, finding.line, finding.function or "", finding.label)
        add(near, key, finding.count, nodeid)


def to_wire(near: NearMisses) -> list[list[Any]]:
    """Plain data a pytest-xdist worker can send."""
    return [[*key, *value] for key, value in near.items()]


def merge_wire(near: NearMisses, wire: list[list[Any]]) -> None:
    for file, line, function, label, count, nodeid in wire:
        key = (str(file), int(line), str(function), str(label))
        add(near, key, int(count), str(nodeid))


def lines(
    near: NearMisses, limit: int, reported: Callable[[str, str, str], bool]
) -> list[str]:
    """The section's lines, the most runs first; [] when there is nothing.

    ``reported`` (label, file, function) says whether another test of the run
    has the same statement as a finding: then it needs no line here.
    """
    places: NearMisses = {}
    for (file, line, function, label), (count, nodeid) in near.items():
        if not reported(label, file, function):
            # one line per place, also when it runs several statements
            add(places, (file, line, function, ""), count, nodeid)
    if not places:
        return []
    ranked = sorted(places.items(), key=lambda entry: (-entry[1][0], entry[0]))
    text = [
        (
            "possible loops with too few runs to be reported "
            f"(pytest -o queryguard_small_repeat_threshold={SMALLEST} reports them):"
        )
    ]
    for (file, line, function, _), (count, nodeid) in ranked[:_SHOWN]:
        where = f"{file}:{line}" + (f" in {function}" if function else "")
        text.append(
            f"  {count} runs at {where}, below the limit of {limit}  ({nodeid})"
        )
    if len(ranked) > _SHOWN:
        text.append(f"  and {len(ranked) - _SHOWN} more")
    return text
