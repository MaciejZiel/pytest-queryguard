"""Check that a baseline file did not grow: no entry in NEW that OLD lacks.

    python -m pytest_queryguard.baseline_diff OLD NEW

OLD is the baseline of the base branch, NEW the one of the change. Both are
read as the plugin reads them (``baseline.load``), so entries are compared in
their portable form and a file written before 1.1.0, with labels in the full
form, matches the same findings as a file written now. Entries removed from
NEW are fixed findings and pass; an entry added to NEW is a finding that was
accepted instead of fixed, and fails.

Exit status: 0 when NEW adds no entry, 1 when it does (the entries are
listed), 2 when a file cannot be read or the arguments are wrong.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .baseline import BaselineError, Identity, load, sorted_identities

_PROG = "pytest-queryguard baseline_diff"
_ADVICE = (
    "Fix these findings instead of adding them to the baseline, or leave out "
    "one on purpose with the queryguard_ignore marker or option."
)
_NO_OLD = (
    "; when the base branch has no baseline yet there is nothing to compare "
    "with, so skip the check"
)


def _entry(identity: Identity) -> str:
    kind, label, file, function = identity
    where = f"{file or '<unknown file>'} in {function or '<unknown function>'}"
    return f"  {kind}  {label}\n    {where}"


def report(old: frozenset[Identity], new: frozenset[Identity]) -> tuple[str, bool]:
    """(the text to print, whether NEW adds entries)."""
    added = sorted_identities(new - old)
    removed = len(old - new)
    noun = "entry" if removed == 1 else "entries"
    gone = f"{removed} {noun} removed" if removed else "no entry removed"
    if not added:
        return f"the baseline did not grow: {gone}\n", False
    noun = "entry" if len(added) == 1 else "entries"
    lines = [
        f"the baseline grew: {len(added)} {noun} added ({gone})",
        *(_entry(identity) for identity in added),
        _ADVICE,
    ]
    return "\n".join(lines) + "\n", True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m pytest_queryguard.baseline_diff",
        description="Exit with 1 when the baseline file NEW has entries that "
        "OLD does not have.",
    )
    parser.add_argument("old", type=Path, help="the baseline of the base branch")
    parser.add_argument("new", type=Path, help="the baseline of the change")
    args = parser.parse_args(argv)
    loaded = []
    for path, which, hint in ((args.old, "base", _NO_OLD), (args.new, "new", "")):
        try:
            # not load()'s message, which tells the plugin's user to create it
            if not path.exists():
                print(f"{_PROG}: {path} does not exist{hint}", file=sys.stderr)
                return 2
            loaded.append(load(path))
        except (BaselineError, OSError) as exc:
            # exists() raises for a directory that cannot be searched
            print(f"{_PROG}: the {which} baseline: {exc}", file=sys.stderr)
            return 2
    old, new = loaded
    text, grew = report(old, new)
    # a label may hold any character; a console that cannot print it gets an
    # escape instead of a UnicodeEncodeError
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(errors="backslashreplace")
    sys.stdout.write(text)
    return 1 if grew else 0


if __name__ == "__main__":
    raise SystemExit(main())
