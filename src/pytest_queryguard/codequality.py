"""GitLab Code Quality report (``--queryguard-codequality=PATH``).

A JSON array of issues with the fields GitLab reads from a CodeClimate
report: ``description``, ``check_name``, ``fingerprint``, ``severity`` and
``location`` (``path`` and ``lines.begin``). It is built from the findings
collected for the SARIF file, so the two files hold the same findings: one
issue per identity, without the ignored and the baselined ones, and without
those that have no location inside the rootdir.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import sarif
from .fileio import atomic_write_text
from .findings import KIND_UNUSED_COLUMNS, KIND_UNUSED_EAGER_LOAD, Finding, message_text

SEVERITY_FAIL = "major"
SEVERITY_WARN = "minor"
SEVERITY_INFO = "info"

# Kinds about loading more than the test reads: one query too wide, not
# queries that grow with the rows. As a warning they are advice.
_ADVICE_KINDS = frozenset({KIND_UNUSED_EAGER_LOAD, KIND_UNUSED_COLUMNS})


def severity(kind: str, level: str) -> str:
    """The issue severity of a finding reported at a SARIF level."""
    if level == sarif.LEVEL_ERROR:
        return SEVERITY_FAIL
    return SEVERITY_INFO if kind in _ADVICE_KINDS else SEVERITY_WARN


# The longest label (a statement) the description shows in full.
_LABEL_LIMIT = 200


def _description(finding: Finding) -> str:
    # GitLab shows the description as one line in the merge request
    first = message_text(finding).splitlines()[0].strip() or finding.label
    if finding.label not in first:
        # "the same statement ran 5 times": which statement
        label = finding.label
        if len(label) > _LABEL_LIMIT:
            label = label[: _LABEL_LIMIT - 3] + "..."
        first = f"{first}: {label}"
    if finding.tests <= 1:
        return first
    # the first line is the text of one test, the one with the earliest line
    peak = finding.count if finding.peak is None else finding.peak
    return (
        f"{first} (one of {finding.tests} tests: {finding.count} times in total, "
        f"up to {peak} in one test)"
    )


def _issue(finding: Finding, level: str, prefix: str) -> dict[str, Any] | None:
    path = sarif.rootdir_path(finding.file)
    if path is None:
        return None  # GitLab needs a file in the repository
    identity = finding.identity
    if prefix:
        path = f"{prefix}/{path}"
        # GitLab merges the reports of every job of a pipeline: the same
        # identity under two subdirectories (a monorepo) is two issues
        kind, label, file, function = identity
        identity = (kind, label, f"{prefix}/{file}", function)
    return {
        "description": _description(finding),
        "check_name": sarif.rule_id(finding.kind),
        "fingerprint": sarif.fingerprint(identity),
        "severity": severity(finding.kind, level),
        "location": {"path": path, "lines": {"begin": finding.line or 1}},
    }


def build(store: sarif.Collected, prefix: str = "") -> tuple[list[dict[str, Any]], int]:
    """(the issues, number of findings left out for lack of a location).

    ``prefix`` is put before every path (see ``sarif.workspace_prefix``). The
    fingerprints are the SARIF ones, of the identity alone, when the prefix is
    empty; otherwise they hash the identity with the prefixed path.
    """
    issues: list[dict[str, Any]] = []
    omitted = 0
    for identity in sorted(store, key=sarif.sort_key):
        finding, level = store[identity]
        issue = _issue(finding, level, prefix) if finding.kind in sarif.KINDS else None
        if issue is None:
            omitted += 1
        else:
            issues.append(issue)
    return issues, omitted


def dumps(issues: list[dict[str, Any]]) -> str:
    text = json.dumps(issues, indent=2, ensure_ascii=False) + "\n"
    # a lone surrogate (a path that is not valid UTF-8) becomes U+FFFD, so the
    # file stays valid UTF-8; no byte order mark, which GitLab rejects
    return sarif.SURROGATE.sub("\ufffd", text)


def write(path: Path, issues: list[dict[str, Any]]) -> None:
    atomic_write_text(path, dumps(issues))
