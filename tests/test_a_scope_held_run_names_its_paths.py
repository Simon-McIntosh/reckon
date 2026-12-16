"""A run held for its write scope is reported with the paths that hold it.

A delivered run whose commit touches a path its declaration does not carry is
held by the write-time scope audit: the run classifies ``blocked`` and its
pointer records the finding, which names the offending path and the command that
widens the declaration. The review reflex requests no review for it, and the
duty a coordinator reads used to say only that no review had been requested --
which does not say that the scope refusal is the cause, or which path caused it.
It now carries the classifier's own detail.

The first case delivers one such run into a temporary crew home and repository
and reads the obligations view's duty. It then widens the declaration and lets
the next pass run, which requests the review. The second case delivers a run the
same audit holds for its orientation echo instead, and shows that hold keeps its
own reason: the duty must not report a scope finding the run does not have.
"""

# ruff: noqa: F811 - the imported fixture is also a test parameter.

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import (
    claims,
    dispatch_sessions,
    recovery_review_dispatch,
    resumption,
    runs,
    stage_receipts,
    station_obligations,
    station_store,
)
from tests.test_scoring_dispatches_its_review import (
    CONFIG,
    _release_armed_producer,
    isolated_project,  # noqa: F401 - fixture
)

PROJECT = "sample"
SESSION = "session-orchestrating"
DECLARED = "src/declared.py"
UNDECLARED = "pyproject.toml"


@pytest.fixture()
def controlled_clock(monkeypatch: pytest.MonkeyPatch):
    """Hold the receipts' clock still, so the deadline is the one the case sets."""
    reading = {"now": datetime(2026, 1, 1, tzinfo=UTC)}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return reading["now"]

    monkeypatch.setattr(stage_receipts, "datetime", Clock)
    return reading


def _git(tree: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments], cwd=tree, check=True, capture_output=True, text=True
    ).stdout.strip()


def _delivered_run(
    config_home: Path,
    repo: Path,
    tmp_path: Path,
    run_id: str,
    *,
    undeclared: str | None = UNDECLARED,
    measure_only: bool = False,
) -> dict:
    """Deliver one run whose commit a real worktree carries.

    The run's own worktree is a real checkout of the fixture repository, so the
    write-time audit reaches its verdict from the commit rather than from
    anything the case wrote down. ``undeclared`` adds a path the declaration
    does not carry and is what makes the audit hold the run; ``measure_only``
    marks the run as one that builds and gates without landing, which is a run
    the reflex holds for a reason of its own.
    """
    tree = tmp_path / "worktrees" / run_id
    _git(repo, "worktree", "add", "--detach", str(tree), "HEAD")
    (tree / "src").mkdir()
    (tree / "src" / "declared.py").write_text("declared = 1\n", encoding="utf-8")
    changed = [DECLARED]
    if undeclared:
        (tree / undeclared).write_text(
            "[project]\nname = 'fixture'\n", encoding="utf-8"
        )
        changed.append(undeclared)
    _git(tree, "add", *changed)
    _git(tree, "config", "user.email", "worker@example.invalid")
    _git(tree, "config", "user.name", "Worker")
    _git(tree, "commit", "-q", "-m", "feat: deliver the scoped change")
    head = _git(tree, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "HEAD")

    manifest = config_home / "manifests" / (run_id + ".md")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    echoed = json.dumps([DECLARED])
    manifest.write_text(
        f"orientation_worktree: {tree}\n"
        f"orientation_base_sha: {base}\n"
        f"orientation_write_paths: {echoed}\n"
        f"node: {run_id}\n"
        "status: complete\n"
        f"commits: {head}\n"
        f"changed_paths: {json.dumps(changed)}\n"
        "landing: delivered\n",
        encoding="utf-8",
    )
    record = {
        "run_id": run_id,
        "project": PROJECT,
        "repo": str(repo),
        "worktree": str(tree),
        "base_sha": base,
        "node": {
            "id": run_id,
            "plan": "fixture",
            "section": "s2",
            "write_paths": [DECLARED],
        },
        "backend": "alpha",
        "launch": "cli",
        "phase": "working",
        "process_alive": False,
        "session": SESSION,
        "manifest_path": str(manifest),
    }
    if measure_only:
        record["measure_only"] = True
    runs._write_json(runs.pointer_path(run_id), record)
    observed = dispatch_sessions.observe(run_id)
    if not measure_only:
        assert observed["orientation_check"]["matched"] is False, observed
    stage_receipts.note_delivery({"run_id": run_id, "to_state": "completed_unpromoted"})
    return observed


def _sweep() -> dict:
    """Run the review pass with the follower of the run's own session armed."""
    with runs.follower_claim(PROJECT, SESSION, delivery="stream"):
        return resumption.sweep(PROJECT, config=CONFIG, launcher=lambda *a, **k: None)


def _duty_rows(report: dict, tmp_path: Path, run_id: str) -> list[dict]:
    """The obligations view's duties for one run, read back from the store."""
    store = station_store.StationStore(tmp_path / "station")
    station_obligations.record_sweep_report(store, PROJECT, SESSION, report)
    rows = station_obligations._with_sweep_failures(
        {"project": PROJECT, "obligations": [], "summary": {}},
        [
            failure
            for failures in station_obligations.prune_sweep_failures(
                store, PROJECT
            ).values()
            for failure in failures
        ],
    )["obligations"]
    return [row for row in rows if str(row.get("run_id") or "") == run_id]


def _deadline_after_delivery(run_id: str, clock: dict) -> None:
    """Move the controlled clock past the review deadline for this run."""
    delivered_at = recovery_review_dispatch.review_stage_instants(run_id)[
        "delivered_at"
    ]
    assert delivered_at, "the delivery receipt was not recorded"
    clock["now"] = datetime.fromisoformat(delivered_at) + timedelta(seconds=601)


def test_a_run_held_for_its_scope_names_the_path_and_the_widen_command(
    isolated_project: tuple[Path, Path],
    tmp_path: Path,
    controlled_clock: dict,
) -> None:
    """The duty names the refusal, the undeclared path and the widen command."""
    config_home, repo = isolated_project
    run_id = "r-scope-held"
    _delivered_run(config_home, repo, tmp_path, run_id)
    _deadline_after_delivery(run_id, controlled_clock)
    try:
        report = _sweep()
        rows = _duty_rows(report, tmp_path, run_id)
        assert rows, report.get("review_requests")
        detail = str(rows[0].get("detail") or "")
        assert "committed path outside declared scope" in detail, detail
        assert UNDECLARED in detail, detail
        assert (
            f"reckon crew widen --run {run_id} --write-path {UNDECLARED}" in detail
        ), detail

        # Widening the declaration clears the finding, and the next pass asks
        # for the review the run was held out of.
        claims.widen_claim(run_id, [UNDECLARED], reason="the commit carried it")
        dispatch_sessions.observe(run_id)
        next_report = _sweep()
        dispatched = [
            row
            for row in next_report["reviews"].get("reports") or ()
            if str(row.get("run_id") or "") == run_id and row.get("dispatched")
        ]
        assert dispatched, next_report["reviews"]
    finally:
        _release_armed_producer()


def test_a_run_held_for_another_reason_keeps_its_own_reason(
    isolated_project: tuple[Path, Path],
    tmp_path: Path,
    controlled_clock: dict,
) -> None:
    """A hold that is not the scope is not reported as one."""
    config_home, repo = isolated_project
    run_id = "r-held-as-a-measurement"
    _delivered_run(
        config_home, repo, tmp_path, run_id, undeclared=None, measure_only=True
    )
    _deadline_after_delivery(run_id, controlled_clock)
    try:
        report = _sweep()
        rows = _duty_rows(report, tmp_path, run_id)
        assert rows, report.get("review_requests")
        detail = str(rows[0].get("detail") or "")
        assert "the run is a measurement run" in detail, detail
        assert "committed path outside declared scope" not in detail, detail
    finally:
        _release_armed_producer()
