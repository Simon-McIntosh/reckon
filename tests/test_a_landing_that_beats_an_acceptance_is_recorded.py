"""An acceptance that loses the race to a landing records the landing.

An acceptance attempt reads a delivered run, re-runs its gate, and only then
reaches the run's record. When another actor — the landing pass, a
coordinator's ``crew complete --land`` — promotes and merges the same run
inside that window, the record the attempt wants to write is already the
landing's, and the run is on the branch. The attempt must settle as landed,
naming the land commit, rather than refuse a run whose head a reader will find
on the primary branch.

At the dispatch base the attempt reads the run's record after the landing has
retired the live pointer and released the worktree, and records
``accepted: false`` with the missing-file error of that read.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon import ledger
from reckon.crew import (
    promotion_requests,
    recovery_review_acceptance,
    review_landing,
    runs,
)
from reckon.crew import review as review_module
from reckon.crew.runs import _write_json, pointer_path
from tests.helpers.git import git as _git
from tests.helpers.landing_repository import (
    PLAN,
    PROJECT,
    _complete_land,
    _write_origin_and_checkout,
    install_in_place_scheduler,
)
from tests.helpers.review import with_positive_control

RUN_ID = "r-20261214T160000000000-a-landing-beats-an-acceptance"
SESSION = "acceptance-session"
GATE = "sh gate.sh"


@pytest.fixture()
def repository(isolated_reckon_home: Path, tmp_path: Path) -> Path:
    _origin, root = _write_origin_and_checkout(tmp_path)
    (root / "gate.sh").write_text(
        '#!/bin/sh\ngrep -q "satisfied" node.txt\n', encoding="utf-8"
    )
    (root / "node.txt").write_text("satisfied\n", encoding="utf-8")
    _git(root, "add", "gate.sh", "node.txt")
    _git(root, "commit", "-q", "-m", "chore: seed the recorded gate")
    _git(root, "push", "-q", "origin", "main")
    (isolated_reckon_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _manifest(tmp_path: Path, head: str, gate_log: Path) -> Path:
    path = tmp_path / "manifest.md"
    path.write_text(
        "\n".join(
            [
                "node: landing-beats-acceptance",
                "status: complete",
                f"commits: [{head}]",
                "changed_paths: candidate.txt",
                f"tests: {GATE}",
                "test_logs:",
                f"  - {gate_log}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def _store_review(*, base: str, head: str) -> None:
    emitted = with_positive_control(
        "\n".join(
            f"SCORE {dimension}: 20" for dimension in review_module.REVIEW_DIMENSIONS
        )
    )
    record = review_module.parse_review(emitted)
    record.update(
        {
            "project": PROJECT,
            "reviewed_run_id": RUN_ID,
            "reviewed_base_sha": base,
            "reviewed_head_sha": head,
            "review_run_id": f"review-of-{RUN_ID}",
        }
    )
    review_module.store_review(record)


def _delivered_run(tmp_path: Path, repository: Path) -> dict[str, object]:
    """A delivered, clean-reviewed implementation whose head is not merged yet."""
    base = _git(repository, "rev-parse", "HEAD")
    worktree = tmp_path / "worktree"
    _git(repository, "worktree", "add", "-q", "--detach", str(worktree), base)
    (worktree / "candidate.txt").write_text("delivered\n", encoding="utf-8")
    _git(worktree, "add", "candidate.txt")
    _git(worktree, "commit", "-q", "-m", "feat: deliver candidate")
    head = _git(worktree, "rev-parse", "HEAD")
    gate_log = tmp_path / "gate.log"
    gate_log.write_text("# command: true\nEXIT=0\n", encoding="utf-8")
    _write_json(
        pointer_path(RUN_ID),
        {
            "run_id": RUN_ID,
            "project": PROJECT,
            "session": SESSION,
            "repo": str(repository),
            "worktree": str(worktree),
            "base_sha": base,
            "suite_command": GATE,
            "launch": "in-harness",
            "role": "implement",
            "backend": "native",
            "created_at": "2026-12-14T16:00:00Z",
            "manifest_path": str(_manifest(tmp_path, head, gate_log)),
            "node": {
                "id": "landing-beats-acceptance",
                "plan": PLAN,
                "section": "s20",
                "time_budget": "20m",
                "role": "implement",
                "write_paths": ["candidate.txt"],
            },
        },
    )
    _store_review(base=base, head=head)
    return {
        "repository": repository,
        "worktree": worktree,
        "base": base,
        "head": head,
        "gate_log": gate_log,
        "run_id": RUN_ID,
    }


def _drive_acceptance() -> dict[str, object]:
    """Run the promotion of the run's acceptance as the service does."""
    promotion_requests.request_promotion(RUN_ID, kind="acceptance")
    service = promotion_requests.PromotionService(width=1)
    service.tick()
    service.settle(timeout=120.0)
    return promotion_requests.read_promotion(RUN_ID)


def test_an_acceptance_that_loses_the_race_records_the_landing(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _delivered_run(tmp_path, repository)
    install_in_place_scheduler(monkeypatch)
    landed: dict[str, object] = {}
    real_prepare = review_landing.prepare_landing

    def prepare_then_land(pointer, head, gate_check, config):
        report = real_prepare(pointer, head, gate_check, config)
        # The lander promotes, merges, pushes and releases the run while the
        # acceptance attempt still holds the pointer it began with.
        result = _complete_land(run)
        landed["output"] = result.output
        landed["exit"] = result.exit_code
        return report

    monkeypatch.setattr(review_landing, "prepare_landing", prepare_then_land)

    receipt = _drive_acceptance()

    assert landed["exit"] == 0, landed["output"]
    assert receipt, "the acceptance recorded no promotion at all"
    assert receipt["phase"] == promotion_requests.PROMOTED, json.dumps(
        receipt, indent=2, default=str
    )
    result = receipt["result"]
    assert result["accepted"] is True
    assert result["landed"] is True
    assert result["promoted_revision"] == run["head"]
    assert str(result["land_commit"] or "").strip(), json.dumps(
        result, indent=2, default=str
    )
    # The land commit is the merge the primary branch carries the head under.
    row_path = ledger.run_path(PROJECT, RUN_ID, repository)
    assert row_path.is_file()
    row = json.loads(row_path.read_text())
    assert row["promoted_revision"] == run["head"]
    assert row["gate"] == "passed"
    assert not [
        obligation
        for obligation in promotion_requests.failure_obligations(PROJECT, SESSION)
        if obligation["run_id"] == RUN_ID
    ], "the obligations view still lists a refused promotion for a landed run"


def test_a_missing_record_without_a_landing_is_still_refused(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _delivered_run(tmp_path, repository)
    install_in_place_scheduler(monkeypatch)

    def prepare_without_landing(pointer, head, gate_check, config):
        return {"integrated_verdict": "passed", "integrated_revision": "HEAD"}

    monkeypatch.setattr(review_landing, "prepare_landing", prepare_without_landing)
    pointer = runs.read_pointer(RUN_ID)
    record = pointer_path(RUN_ID)
    record.unlink()

    report = recovery_review_acceptance.accept_clean_review(pointer)

    assert report is not None
    assert report["accepted"] is False, json.dumps(report, indent=2, default=str)
    reason = str(report.get("reason") or "")
    assert str(record) in reason, reason
    assert not ledger.run_path(PROJECT, RUN_ID, repository).exists()
