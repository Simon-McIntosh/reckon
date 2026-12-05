"""A gate or landing job's scratch cleanup reports a count, not a line per path.

The job wrapper removes the scratch tree it built from its EXIT trap. Printed
per removed path, a tree of a few thousand entries adds a thousand lines to the
log promotion reads and keeps. The trap's function prints one line naming how
many paths were removed, and the paths it could not remove, because a path left
behind is the one fact the per-path listing carried that a count does not.
"""

from __future__ import annotations

import inspect
import os
import shlex
import subprocess
from pathlib import Path

import pytest

from reckon.crew import landing_measure


def _run_job_cleanup(scratch: Path) -> subprocess.CompletedProcess[str]:
    """Run the EXIT-trap cleanup the job wrapper splices into its script."""
    script = "\n".join(
        [
            "set -euo pipefail",
            landing_measure.SCRATCH_CLEANUP_FUNCTION,
            f"scratch={shlex.quote(str(scratch))}",
            'trap \'status=$?; clear_scratch; printf "EXIT=%s\\n" "$status"\' EXIT',
            "exit 0",
        ]
    )
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )


def _cleanup_lines(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [
        line
        for line in (result.stdout + result.stderr).splitlines()
        if not line.startswith("EXIT=")
    ]


def test_a_thousand_entry_tree_costs_a_count_not_a_line_per_path(tmp_path):
    scratch = tmp_path / "job-scratch"
    scratch.mkdir()
    for index in range(10):
        directory = scratch / f"d{index}"
        directory.mkdir()
        for file_index in range(99):
            (directory / f"f{file_index}").write_text("", encoding="utf-8")
    # ten directories and 990 files: the 1,000 entries the done-when runs over.
    assert sum(1 for _ in scratch.rglob("*")) == 1000

    result = _run_job_cleanup(scratch)

    lines = _cleanup_lines(result)
    assert len(lines) <= 5, lines
    assert any("1000" in line for line in lines), lines
    assert not scratch.exists()


def test_a_path_the_cleanup_cannot_remove_is_named(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root removes a read-only directory, so no path is left behind")
    scratch = tmp_path / "job-scratch"
    locked = scratch / "locked"
    locked.mkdir(parents=True)
    held = locked / "held.txt"
    held.write_text("data", encoding="utf-8")
    locked.chmod(0o500)
    try:
        result = _run_job_cleanup(scratch)
    finally:
        locked.chmod(0o700)

    lines = _cleanup_lines(result)
    assert result.returncode == 0, result.stderr
    assert any("held.txt" in line or "locked" in line for line in lines), lines
    assert len(lines) <= 5, lines


def test_neither_job_script_removes_paths_one_per_line():
    source = inspect.getsource(landing_measure)
    assert "rm -rvf" not in source
    assert source.count("trap 'status=$?; clear_scratch;") == 2
