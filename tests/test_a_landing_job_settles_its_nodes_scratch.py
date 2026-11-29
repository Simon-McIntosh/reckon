"""A landing job settles the run scratch copies its node holds.

A worker's scratch lives on the node its step ran on, and it was settled only
where a worker launched or a step started. A debug node that afterwards ran
only landing measurements was never settled: on 24 November 98dci4-clu-3143's
temp disk filled with ended runs' copies until every landing placed there failed
for want of space. The landing job now settles its own node, against the
host-wide scratch root and the crew home's run records whatever its own
temporary root is, and prints each removal into its log.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from reckon.crew import dispatch_launch, landing_measure
from tests.test_a_runs_scratch_is_removed_on_the_host_that_made_it import (
    _finished_run_directory,
    _live_pointer,
)

ENDED = "r-20261118T063324294922-an-ended-run"
LIVE = "r-20261129T120000000000-a-live-run"


@pytest.fixture()
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "crew-home"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.delenv("RECKON_RUN_STORE", raising=False)
    host_root = tmp_path / "host-scratch"
    host_root.mkdir()
    monkeypatch.setattr(
        dispatch_launch, "worker_scratch_root_default", lambda: host_root
    )
    # A landing job points its own temporary root at a private directory.
    private = tmp_path / "landing-job-scratch"
    private.mkdir()
    monkeypatch.setenv(dispatch_launch.WORKER_SCRATCH_ROOT_ENV, str(private))
    return host_root, private


def _copy(root: Path, run_id: str) -> Path:
    directory = root / run_id
    directory.mkdir()
    (directory / "left-behind.txt").write_text("x" * 64, encoding="utf-8")
    return directory


def test_an_ended_runs_copy_is_removed_and_a_live_one_kept(
    roots: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    host_root, private = roots
    ended = _copy(host_root, ENDED)
    live = _copy(host_root, LIVE)
    _finished_run_directory(ENDED)
    _live_pointer(LIVE)
    private_copy = _copy(private, ENDED)

    report = landing_measure.settle_node_scratch("node-under-test")

    assert not ended.exists()
    assert live.exists()
    assert private_copy.exists(), "the job's private root is not the one settled"
    assert report["removed"] == [str(ended)]
    printed = capsys.readouterr().out
    assert f"scratch settle on node-under-test removed {ended}" in printed


def test_the_sweep_entry_settles_after_sweeping(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        landing_measure,
        "sweep_stale_arm_trees",
        lambda **kwargs: calls.append("sweep"),
    )
    monkeypatch.setattr(
        landing_measure,
        "settle_node_scratch",
        lambda node: calls.append(f"settle {node}") or {},
    )
    landing_measure.sweep_arm_trees_entry("3600", "node-under-test")
    assert calls == ["sweep", "settle node-under-test"]


def test_a_settling_failure_is_printed_not_raised(
    roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from reckon.crew import gc

    def failing(**_kwargs):
        raise OSError("disk unreadable")

    monkeypatch.setattr(gc, "settle_run_scratch", failing)
    report = landing_measure.settle_node_scratch("node-under-test")
    assert report["removed"] == []
    assert "failed: OSError: disk unreadable" in capsys.readouterr().out
