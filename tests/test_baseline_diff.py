"""``python -m pytest_queryguard.baseline_diff OLD NEW``: the baseline must not grow."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from pytest_queryguard import baseline, baseline_diff

REL = ("relationship-load", "Order.customer", "app/orders.py", "list_orders")
COL = ("column-load", "Order.notes", "app/orders.py", "show_order")
# a repeated-statement label as a file written before 1.1.0 has it, with the
# driver's placeholder and quoted names, and as the plugin writes it now
SQL_OLD = (
    "repeated-statement",
    'SELECT "customer".id FROM "customer" WHERE "customer".id = %(pk_1)s',
    "app/customers.py",
    "load",
)
# computed, not spelled out: the portable form is baseline.py's to define
SQL_NEW = baseline.portable(SQL_OLD)


def _write(path: Path, *identities: baseline.Identity) -> Path:
    path.write_text(baseline.dumps(identities), encoding="utf-8")
    return path


def _raw(path: Path, *identities: baseline.Identity) -> Path:
    """A file with the labels exactly as given, as an older release wrote them."""
    entries = [
        {"kind": k, "label": label, "file": f, "function": fn}
        for k, label, f, fn in identities
    ]
    path.write_text(json.dumps({"version": 1, "findings": entries}), encoding="utf-8")
    return path


def _run(
    capsys: pytest.CaptureFixture[str], old: Path, new: Path
) -> tuple[int, str, str]:
    code = baseline_diff.main([str(old), str(new)])
    out, err = capsys.readouterr()
    return code, out, err


def test_the_same_file_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _write(tmp_path / "old.json", REL, COL)
    new = _write(tmp_path / "new.json", COL, REL)
    code, out, err = _run(capsys, old, new)
    assert (code, err) == (0, "")
    assert out == "the baseline did not grow: no entry removed\n"


def test_removals_only_pass(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old = _write(tmp_path / "old.json", REL, COL)
    new = _write(tmp_path / "new.json", COL)
    code, out, _ = _run(capsys, old, new)
    assert code == 0
    assert out == "the baseline did not grow: 1 entry removed\n"
    code, out, _ = _run(capsys, old, _write(tmp_path / "empty.json"))
    assert code == 0
    assert out == "the baseline did not grow: 2 entries removed\n"


def test_an_addition_fails_and_lists_the_added_entries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _write(tmp_path / "old.json", REL)
    new = _write(tmp_path / "new.json", COL, SQL_NEW)
    code, out, err = _run(capsys, old, new)
    assert (code, err) == (1, "")
    lines = out.splitlines()
    assert lines[0] == "the baseline grew: 2 entries added (1 entry removed)"
    # sorted by kind, label, file, function
    assert lines[1:5] == [
        "  column-load  Order.notes",
        "    app/orders.py in show_order",
        f"  repeated-statement  {SQL_NEW[1]}",
        "    app/customers.py in load",
    ]
    assert "queryguard_ignore" in lines[5]


def test_an_entry_without_file_or_function_is_listed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _write(tmp_path / "old.json")
    new = _write(tmp_path / "new.json", ("missing-index", "orders", None, None))
    code, out, _ = _run(capsys, old, new)
    assert code == 1
    assert "    <unknown file> in <unknown function>" in out.splitlines()


def test_old_format_labels_match_the_portable_form(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # a baseline written before 1.1.0 and the same baseline rewritten now
    assert SQL_NEW[1] != SQL_OLD[1]
    assert '"' not in SQL_NEW[1] and "%(" not in SQL_NEW[1]
    old = _raw(tmp_path / "old.json", SQL_OLD, REL)
    new = _write(tmp_path / "new.json", SQL_NEW, REL)
    code, out, _ = _run(capsys, old, new)
    assert (code, out) == (0, "the baseline did not grow: no entry removed\n")
    # and the other way round: an old-format label in NEW adds nothing either
    code, _, _ = _run(capsys, new, _raw(tmp_path / "new-old.json", SQL_OLD))
    assert code == 0


def test_a_missing_old_file_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    new = _write(tmp_path / "new.json", REL)
    code, out, err = _run(capsys, tmp_path / "nope.json", new)
    assert (code, out) == (2, "")
    assert "nope.json does not exist" in err
    # not the plugin's hint, which would create the file
    assert "--queryguard-update-baseline" not in err


def test_a_missing_new_file_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _write(tmp_path / "old.json", REL)
    code, out, err = _run(capsys, old, tmp_path / "nope.json")
    assert (code, out) == (2, "")
    assert "nope.json does not exist" in err


@pytest.mark.parametrize(
    "text",
    ["", "not json", '{"findings": []}', '{"version": 2, "findings": []}'],
)
def test_an_unreadable_file_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(text, encoding="utf-8")
    good = _write(tmp_path / "good.json", REL)
    for old, new in ((bad, good), (good, bad)):
        code, out, err = _run(capsys, old, new)
        assert (code, out) == (2, "")
        side = "base" if old is bad else "new"
        assert err.startswith(f"pytest-queryguard baseline_diff: the {side} baseline: ")
        assert "bad.json" in err


def test_an_os_error_exits_with_2_not_1(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1 means "the baseline grew"; a file that cannot be reached is not that
    old = _write(tmp_path / "old.json", REL)

    def denied(self: Path) -> bool:
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "exists", denied)
    code, out, err = _run(capsys, old, old)
    assert (code, out) == (2, "")
    assert "the base baseline: " in err and "Permission denied" in err


def test_wrong_arguments_exit_with_2(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        baseline_diff.main(["only-one.json"])
    assert raised.value.code == 2


def test_it_runs_as_a_module(tmp_path: Path) -> None:
    old = _write(tmp_path / "old.json")
    new = _write(
        tmp_path / "new.json", ("relationship-load", "Café.ñ", "app/é.py", "f")
    )
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "pytest_queryguard.baseline_diff",
            str(old),
            str(new),
        ],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 1, result.stderr
    assert "  relationship-load  Café.ñ" in result.stdout.splitlines()
