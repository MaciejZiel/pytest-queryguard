"""The GitLab Code Quality report (``--queryguard-codequality=PATH``)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pytest_queryguard import baseline, codequality, sarif
from pytest_queryguard.findings import (
    KIND_RELATIONSHIP,
    KIND_REPEAT,
    KIND_UNUSED_COLUMNS,
    KIND_UNUSED_EAGER_LOAD,
    Finding,
)

# pytester runs sessions in-process, so the outer plugin sees their queries too.
pytestmark = pytest.mark.allow_nplusone

MODELS = (Path(__file__).parent / "models.py").read_text()

LOOP = """
import pytest
from qgmodels import Customer, Order, make_sync_session


def test_loop():
    session = make_sync_session()
    for order in session.query(Order).all():
        _ = order.customer.name


def test_other_loop():
    session = make_sync_session()
    for customer in session.query(Customer).all():
        _ = customer.orders
"""

SEVERITIES = {"info", "minor", "major", "critical", "blocker"}


@pytest.fixture(autouse=True)
def _no_gitlab_project_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    # the suite may itself run in GitLab CI, which sets it
    monkeypatch.delenv("CI_PROJECT_DIR", raising=False)


def _finding(**kwargs: Any) -> Finding:
    values: dict[str, Any] = {
        "kind": KIND_RELATIONSHIP,
        "label": "Order.customer",
        "file": "app/orders.py",
        "function": "list_orders",
        "message": "  Order.customer was lazy-loaded 3 times\n  fix: joinedload",
        "line": 12,
        "count": 3,
    }
    values.update(kwargs)
    return Finding(**values)


def _issues(
    *findings: Finding, level: str = sarif.LEVEL_ERROR, prefix: str = ""
) -> list[dict[str, Any]]:
    store: sarif.Collected = {}
    for f in findings:
        sarif.add(store, f, level)
    return codequality.build(store, prefix)[0]


def check_codequality(issues: Any) -> None:
    """The fields and types GitLab's Code Quality report format requires."""
    assert isinstance(issues, list)
    for issue in issues:
        assert isinstance(issue["description"], str) and issue["description"]
        assert isinstance(issue["check_name"], str) and issue["check_name"]
        assert isinstance(issue["fingerprint"], str) and issue["fingerprint"]
        assert issue["severity"] in SEVERITIES
        path = issue["location"]["path"]
        assert isinstance(path, str) and path
        assert not path.startswith(("/", "./")) and "\\" not in path
        begin = issue["location"]["lines"]["begin"]
        assert isinstance(begin, int) and begin >= 1


# --- the document ---


def test_document_shape() -> None:
    issues = _issues(_finding())
    check_codequality(issues)
    assert issues == [
        {
            "description": "Order.customer was lazy-loaded 3 times",
            "check_name": "queryguard/relationship-load",
            "fingerprint": sarif.fingerprint(_finding().identity),
            "severity": "major",
            "location": {"path": "app/orders.py", "lines": {"begin": 12}},
        }
    ]


def test_the_fingerprint_is_the_sarif_identity_hash() -> None:
    (issue,) = _issues(_finding())
    store: sarif.Collected = {}
    sarif.add(store, _finding(), sarif.LEVEL_ERROR)
    (result,) = sarif.build(store, "1")[0]["runs"][0]["results"]
    assert issue["fingerprint"] == result["partialFingerprints"][sarif.FINGERPRINT_KEY]
    assert len(issue["fingerprint"]) == 64
    int(issue["fingerprint"], 16)


def test_the_fingerprint_follows_the_identity_only() -> None:
    (a,) = _issues(_finding(line=12, count=3))
    (b,) = _issues(_finding(line=99, count=50, message="other"))
    assert a["fingerprint"] == b["fingerprint"]
    assert a["location"]["lines"]["begin"] != b["location"]["lines"]["begin"]
    (c,) = _issues(_finding(label="Order.items"))
    assert c["fingerprint"] != a["fingerprint"]


@pytest.mark.parametrize(
    ("kind", "level", "expected"),
    [
        (KIND_RELATIONSHIP, sarif.LEVEL_ERROR, "major"),
        (KIND_RELATIONSHIP, sarif.LEVEL_WARNING, "minor"),
        (KIND_REPEAT, sarif.LEVEL_WARNING, "minor"),
        (KIND_UNUSED_EAGER_LOAD, sarif.LEVEL_WARNING, "info"),
        (KIND_UNUSED_COLUMNS, sarif.LEVEL_WARNING, "info"),
        (KIND_UNUSED_COLUMNS, sarif.LEVEL_ERROR, "major"),
    ],
)
def test_severity(kind: str, level: str, expected: str) -> None:
    assert codequality.severity(kind, level) == expected
    (issue,) = _issues(_finding(kind=kind), level=level)
    assert issue["severity"] == expected


def test_a_finding_from_several_tests_says_so_in_one_line() -> None:
    issues = _issues(_finding(count=3), _finding(count=4, line=20))
    (issue,) = issues
    assert issue["description"] == (
        "Order.customer was lazy-loaded 3 times "
        "(one of 2 tests: 7 times in total, up to 4 in one test)"
    )
    assert issue["location"]["lines"]["begin"] == 12


def test_a_description_without_the_label_names_it() -> None:
    sql = "SELECT orders.id FROM orders WHERE orders.id = ?"
    (issue,) = _issues(
        _finding(
            kind=KIND_REPEAT, label=sql, message="  the same statement ran 5 times"
        )
    )
    assert issue["description"] == f"the same statement ran 5 times: {sql}"
    (long,) = _issues(
        _finding(kind=KIND_REPEAT, label="SELECT " + "x, " * 200, message="  ran")
    )
    assert len(long["description"]) == len("ran: ") + 200
    assert long["description"].endswith("...")


def test_the_prefix_is_part_of_the_fingerprint() -> None:
    # GitLab merges the reports of all jobs: two subdirectories, two issues
    (plain,) = _issues(_finding())
    (a,) = _issues(_finding(), prefix="services/a")
    (b,) = _issues(_finding(), prefix="services/b")
    assert len({plain["fingerprint"], a["fingerprint"], b["fingerprint"]}) == 3
    assert a["fingerprint"] == sarif.fingerprint(
        (KIND_RELATIONSHIP, "Order.customer", "services/a/app/orders.py", "list_orders")
    )


@pytest.mark.parametrize("file", [None, "/abs/app.py", "C:\\abs\\app.py"])
def test_findings_without_a_repository_location_are_left_out(
    file: str | None,
) -> None:
    store: sarif.Collected = {}
    sarif.add(store, _finding(file=file), sarif.LEVEL_ERROR)
    assert codequality.build(store) == ([], 1)


def test_paths_are_posix_and_take_the_prefix() -> None:
    (issue,) = _issues(_finding(file="app\\orders.py"), prefix="backend")
    assert issue["location"]["path"] == "backend/app/orders.py"


def test_a_missing_line_becomes_line_one() -> None:
    (issue,) = _issues(_finding(line=None))
    assert issue["location"]["lines"]["begin"] == 1


def test_issues_are_sorted_as_sarif_results() -> None:
    issues = _issues(
        _finding(label="Z.z", file="b.py"),
        _finding(label="A.a", file="a.py"),
        _finding(kind=KIND_REPEAT, label="SELECT 1", file="a.py"),
    )
    assert [i["check_name"] for i in issues] == [
        "queryguard/relationship-load",
        "queryguard/relationship-load",
        "queryguard/repeated-statement",
    ]
    assert [i["location"]["path"] for i in issues] == ["a.py", "b.py", "a.py"]


def test_the_file_is_utf8_without_a_byte_order_mark(tmp_path: Path) -> None:
    path = tmp_path / "gl-code-quality.json"
    codequality.write(path, _issues(_finding(file="caf\udce9/ü.py")))
    raw = path.read_bytes()
    assert raw.startswith(b"[")
    (issue,) = json.loads(raw.decode("utf-8"))  # strict: no lone surrogates
    assert issue["location"]["path"] == "caf\ufffd/ü.py"


# --- the plugin ---


@pytest.fixture
def project(pytester: pytest.Pytester) -> pytest.Pytester:
    pytester.makepyfile(qgmodels=MODELS, test_a=LOOP)
    return pytester


def _read(path: Path) -> list[dict[str, Any]]:
    issues = json.loads(path.read_text(encoding="utf-8"))
    check_codequality(issues)
    return issues  # type: ignore[no-any-return]


def test_the_run_writes_the_report(project: pytest.Pytester) -> None:
    result = project.runpytest("--queryguard-codequality=out/gl.json")
    result.assert_outcomes(failed=2)
    result.stdout.fnmatch_lines(
        ["*queryguard: Code Quality report written*", "*gl.json: 2 issues"]
    )
    issues = _read(project.path / "out" / "gl.json")
    assert [(i["description"], i["severity"]) for i in issues] == [
        ("Customer.orders was lazy-loaded 3 times", "major"),
        ("Order.customer was lazy-loaded 3 times", "major"),
    ]
    assert issues[1]["location"] == {"path": "test_a.py", "lines": {"begin": 8}}


def test_the_report_and_sarif_agree(project: pytest.Pytester) -> None:
    project.runpytest("--queryguard-codequality=gl.json", "--queryguard-sarif=qg.sarif")
    issues = _read(project.path / "gl.json")
    sarif_doc = json.loads((project.path / "qg.sarif").read_text())
    results = sarif_doc["runs"][0]["results"]
    assert [i["fingerprint"] for i in issues] == [
        r["partialFingerprints"][sarif.FINGERPRINT_KEY] for r in results
    ]
    assert [i["location"]["lines"]["begin"] for i in issues] == [
        r["locations"][0]["physicalLocation"]["region"]["startLine"] for r in results
    ]


def test_no_flag_writes_nothing(project: pytest.Pytester) -> None:
    result = project.runpytest()
    assert list(project.path.glob("*.json")) == []
    result.stdout.no_fnmatch_line("*Code Quality*")


def test_a_clean_run_writes_an_empty_array(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_a="def test_ok():\n    pass\n")
    result = pytester.runpytest("--queryguard-codequality=gl.json")
    result.assert_outcomes(passed=1)
    assert (pytester.path / "gl.json").read_text() == "[]\n"
    result.stdout.fnmatch_lines(["*gl.json: 0 issues"])


def test_warn_mode_gives_minor_issues(project: pytest.Pytester) -> None:
    project.runpytest("--queryguard-codequality=gl.json", "--queryguard-mode=warn")
    assert {i["severity"] for i in _read(project.path / "gl.json")} == {"minor"}


def test_the_fingerprint_survives_a_line_shift(project: pytest.Pytester) -> None:
    project.runpytest("--queryguard-codequality=before.json")
    (project.path / "test_a.py").write_text(
        "# moved down\n" * 4 + (project.path / "test_a.py").read_text()
    )
    project.runpytest("--queryguard-codequality=after.json")
    before = _read(project.path / "before.json")
    after = _read(project.path / "after.json")
    assert [i["fingerprint"] for i in after] == [i["fingerprint"] for i in before]
    assert [i["location"]["lines"]["begin"] for i in after] == [
        i["location"]["lines"]["begin"] + 4 for i in before
    ]


def test_baselined_findings_are_left_out_new_ones_stay(
    project: pytest.Pytester,
) -> None:
    project.runpytest("--queryguard-baseline=b.json", "--queryguard-update-baseline")
    path = project.path / "b.json"
    kept = [i for i in baseline.load(path) if i[1] != "Customer.orders"]
    path.write_text(baseline.dumps(kept))
    project.runpytest(
        "--queryguard-baseline=b.json", "--queryguard-codequality=gl.json"
    )
    assert [i["description"] for i in _read(project.path / "gl.json")] == [
        "Customer.orders was lazy-loaded 3 times"
    ]


def test_ignored_findings_are_left_out(project: pytest.Pytester) -> None:
    project.makeini(
        "[pytest]\nqueryguard_ignore =\n    relationship-load Order.customer\n"
    )
    project.runpytest("--queryguard-codequality=gl.json")
    assert [i["description"] for i in _read(project.path / "gl.json")] == [
        "Customer.orders was lazy-loaded 3 times"
    ]


def test_paths_are_relative_to_the_gitlab_project_dir(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the rootdir is the pytester directory; the "repository" is its parent
    monkeypatch.setenv("CI_PROJECT_DIR", str(project.path.parent))
    project.runpytest("--queryguard-codequality=gl.json")
    paths = {i["location"]["path"] for i in _read(project.path / "gl.json")}
    assert paths == {f"{project.path.name}/test_a.py"}


def test_github_workspace_does_not_move_the_paths(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_WORKSPACE", str(project.path.parent))
    project.runpytest("--queryguard-codequality=gl.json")
    paths = {i["location"]["path"] for i in _read(project.path / "gl.json")}
    assert paths == {"test_a.py"}


def test_empty_path_is_a_usage_error(project: pytest.Pytester) -> None:
    result = project.runpytest("--queryguard-codequality=")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*--queryguard-codequality needs a path*"])


def test_a_write_error_is_reported_not_raised(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(path: Path, text: str) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(codequality, "atomic_write_text", fail)
    result = project.runpytest("--queryguard-codequality=gl.json")
    result.assert_outcomes(failed=2)
    result.stdout.fnmatch_lines(
        ["*queryguard Code Quality could not write *gl.json: read-only*"]
    )


def test_an_error_in_the_sarif_writer_does_not_stop_the_report(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pytest_queryguard import plugin

    def broken(settings: Any) -> None:
        raise RuntimeError("SARIF broke")

    monkeypatch.setattr(plugin, "_write_sarif", broken)
    result = project.runpytest(
        "--queryguard-sarif=qg.sarif", "--queryguard-codequality=gl.json"
    )
    result.assert_outcomes(failed=2)
    assert len(_read(project.path / "gl.json")) == 2
    result.stdout.fnmatch_lines(["*SARIF broke*"])
    result.stdout.fnmatch_lines(["*gl.json: 2 issues"])


def test_no_report_is_written_after_an_interrupted_run(
    project: pytest.Pytester,
) -> None:
    project.makepyfile(test_broken="import no_such_module_anywhere\n")
    path = project.path / "gl.json"
    path.write_text("previous")
    result = project.runpytest("--queryguard-codequality=gl.json")
    assert result.ret == pytest.ExitCode.INTERRUPTED
    assert path.read_text() == "previous"
    result.stdout.fnmatch_lines(["*queryguard Code Quality not written: the run was*"])


def test_collect_only_writes_no_report(project: pytest.Pytester) -> None:
    result = project.runpytest("--collect-only", "--queryguard-codequality=gl.json")
    assert not (project.path / "gl.json").exists()
    result.stdout.fnmatch_lines(
        ["*queryguard Code Quality not written: --collect-only*"]
    )


# --- pytest-xdist ---

COUNT_WRITES = """
import os

from pytest_queryguard import codequality

_write = codequality.write


def _counted(path, issues):
    with open({log!r}, "a") as log:
        log.write(f"{{os.getpid()}}\\n")
    _write(path, issues)


codequality.write = _counted
"""


@pytest.mark.parametrize("workers", [2, 4])
def test_the_controller_writes_the_report_once(
    project: pytest.Pytester, workers: int
) -> None:
    pytest.importorskip("xdist")
    log = project.path / "writes.log"
    project.makeconftest(COUNT_WRITES.format(log=str(log)))
    args = ("-p", "no:cacheprovider")
    project.runpytest_subprocess(*args, "--queryguard-codequality=serial.json")
    log.unlink()
    result = project.runpytest_subprocess(
        *args, "-n", str(workers), "--queryguard-codequality=parallel.json"
    )
    result.assert_outcomes(failed=2)
    result.stdout.fnmatch_lines(["*parallel.json: 2 issues"])
    assert len(log.read_text().splitlines()) == 1
    serial = (project.path / "serial.json").read_text()
    assert (project.path / "parallel.json").read_text() == serial
