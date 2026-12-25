"""The plugin closes what it opens.

pytest turns an unclosed handle into a warning of whichever test is running
when it is collected, and ``filterwarnings = error`` turns that into a
failure of a test that did nothing wrong.
"""

from __future__ import annotations

import warnings
from pathlib import Path

from pytest_queryguard import callsite


def test_looking_for_source_packages_closes_the_folders(tmp_path: Path) -> None:
    for package in ("shop", "blog"):
        (tmp_path / package).mkdir()
        # more than one entry: the search stops at the first .py file
        for module in ("a.py", "b.py", "c.py"):
            (tmp_path / package / module).touch()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        names = callsite._source_packages(str(tmp_path))
    assert names == {"shop", "blog"}
    assert [str(w.message) for w in caught] == []
