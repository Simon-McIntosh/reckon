"""An excused merged-head gate reads alike on every landing path.

A delivery may declare its gate for an environment the landing does not have:
the command names paths neither the run's base revision nor the merged tree
holds, so the merged-head re-run collects nothing because the repository never
held what that tree measures. §71 taught the landing measure that absence is not
a merge finding, but review acceptance read only an integrated verdict of
"passed", so the same delivery landed through one path and was refused through
the other.

Both paths now record the excuse under one verdict — "excused" — and read it
through one reader. The cases below assert the mechanism rather than the
outcome alone: an excused gate is accepted by the landing measure and by review
acceptance, each naming the excuse; a gate the merged tree can run and that
fails is refused by both, so the excuse never covers a real divergence.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon import ledger
from reckon.crew import landing_measure, recovery, review_landing
from reckon.crew import review as review_module
from reckon.crew.runs import _write_json, crew_home, pointer_path
from tests.helpers.git import git as _git
from tests.helpers.landing_repository import (
    PLAN,
    PROJECT,
    _write_origin_and_checkout,
)
from tests.helpers.review import with_positive_control

RUN_ID = "r-20261130T110000000000-excused-gate"
EXCUSED_GATE = "sh tests/gpu_only/run.sh"
HELD_GATE = "sh tests/held/fail.sh"
HERE = "candidate.txt"


@pytest.fixture(autouse=True)
def real_crew_home_is_not_a_fixture_target() -> None:
    """No fixture may reach the workstation's real crew pointer directory."""
    real_pointer = (
        Path.home() / ".config" / "reckon" / "crew" / "live" / f"{RUN_ID}.json"
    )
    assert not real_pointer.exists()
    yield
    assert not real_pointer.exists()


@pytest.fixture()
def repository(isolated_reckon_home: Path, tmp_path: Path) -> Path:
    """A checkout with a bare origin and the project's docs mount."""
    assert crew_home().is_relative_to(isolated_reckon_home)
    _origin, root = _write_origin_and_checkout(tmp_path)
    (isolated_reckon_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}),
        encoding="utf-8",
    )
    return root


def _arm(exit_status: int, failure_ids: tuple[str, ...] = ()) -> landing_measure.Arm:
    """A measured arm with no scheduler behind it."""
    return landing_measure.Arm(
        command=("sh", "-c", "whatever the run declared"),
        exit_status=exit_status,
        failure_ids=failure_ids,
    )


def _pointer(repository: Path, *, base: str) -> dict:
    return {
        "run_id": RUN_ID,
        "project": PROJECT,
        "repo": str(repository),
        "base_sha": base,
        "gate_declaration": {
            "reason": "the node's programs only run where this tree is",
        },
    }


def _replay(repository: Path, pointer: dict, arm: landing_measure.Arm, monkeypatch):
    """Run the landing measure with the arm's submission replaced."""
    monkeypatch.setattr(landing_measure, "_arm", lambda *_a, **_k: arm)
    candidate = _git(repository, "rev-parse", "HEAD")
    gate_check = {"command": EXCUSED_GATE, "exit_status": 0}
    return review_landing.replay_candidate(pointer, candidate, gate_check)


def test_the_landing_measure_accepts_an_excused_gate(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate names paths neither tree holds, so its absence is excused."""
    base = _git(repository, "rev-parse", "HEAD")
    pointer = _pointer(repository, base=base)

    report = _replay(repository, pointer, _arm(exit_status=4), monkeypatch)

    assert report["integrated_verdict"] == "excused"
    assert review_landing.gate_report_refusal(report) == ""
    assert "neither the run's base revision nor the merged revision" in report["reason"]


def test_the_landing_measure_refuses_a_held_gate_that_fails(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The merged tree holds the path the gate names, so a red re-run is refused."""
    (repository / "tests" / "held").mkdir(parents=True)
    (repository / "tests" / "held" / "fail.sh").write_text("exit 1\n", encoding="utf-8")
    _git(repository, "add", "tests/held/fail.sh")
    _git(repository, "commit", "-q", "-m", "test: seed the held gate")
    base = _git(repository, "rev-parse", "HEAD")
    pointer = {
        **_pointer(repository, base=base),
        "gate_declaration": {
            "reason": "the node's programs only run where this tree is",
        },
    }

    arm = _arm(exit_status=1, failure_ids=("tests/held/fail.sh::test_x",))
    candidate = _git(repository, "rev-parse", "HEAD")
    monkeypatch.setattr(landing_measure, "_arm", lambda *_a, **_k: arm)
    report = review_landing.replay_candidate(
        pointer, candidate, {"command": HELD_GATE, "exit_status": 0}
    )

    assert report["integrated_verdict"] == "failed"
    assert report.get("measured_elsewhere") is None
    assert review_landing.gate_report_refusal(report)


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
            "review_run_id": f"review-of-{RUN_ID}@x",
        }
    )
    review_module.store_review(record)


def _land_and_review(repository: Path, tmp_path: Path, *, gate: str) -> str:
    """Land a clean-reviewed run whose recorded gate names ``gate``, and push it."""
    base = _git(repository, "rev-parse", "HEAD")
    (repository / HERE).write_text("delivered\n", encoding="utf-8")
    _git(repository, "add", HERE)
    _git(repository, "commit", "-q", "-m", "feat: land the run deliverable")
    _git(repository, "push", "-q", "origin", "main")
    commit = _git(repository, "rev-parse", "HEAD")

    manifest = tmp_path / "manifests" / f"{RUN_ID}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    gate_log = tmp_path / "gate.log"
    gate_log.write_text("the gate ran where the node's programs are\nEXIT=0\n")
    manifest.write_text(
        "node: excused-gate\n"
        "status: complete\n"
        f"commits: {commit}\n"
        f"changed_paths: {HERE}\n"
        f"tests: {gate}\n"
        f"test_logs:\n  - {gate_log}\n",
        encoding="utf-8",
    )
    _write_json(
        pointer_path(RUN_ID),
        {
            "run_id": RUN_ID,
            "project": PROJECT,
            "repo": str(repository),
            "worktree": str(repository),
            "base_sha": base,
            "launch": "in-harness",
            "role": "implement",
            "backend": "native",
            "created_at": "2026-01-01T00:00:00Z",
            "manifest_path": str(manifest),
            "gate_declaration": {
                "reason": "the node's programs only run where this tree is",
            },
            "node": {
                "id": "excused-gate",
                "plan": PLAN,
                "section": "s2",
                "time_budget": "25m",
                "role": "implement",
                "write_paths": [HERE],
            },
        },
    )
    _store_review(base=base, head=commit)
    return commit


def _sweep() -> dict:
    return recovery.dispatch_awaiting_reviews(
        project=PROJECT, launcher=lambda *args, **kwargs: 0
    )


def test_review_acceptance_accepts_an_excused_gate(
    repository: Path, tmp_path: Path
) -> None:
    """The delivery the landing measure accepts is accepted here too."""
    _land_and_review(repository, tmp_path, gate=EXCUSED_GATE)

    report = _sweep()

    assert report["accepted"] == [RUN_ID], report
    outcome = next(
        entry for entry in report["reports"] if entry.get("run_id") == RUN_ID
    )
    assert outcome["accepted"] is True, outcome
    assert outcome["gate_report"]["integrated_verdict"] == "excused"
    assert (
        "neither the run's base revision nor the merged revision"
        in (outcome["gate_report"]["reason"])
    )
    assert [row["run_id"] for row in ledger.runs(PROJECT, root=repository)] == [RUN_ID]


def test_review_acceptance_refuses_a_held_gate_that_fails(
    repository: Path, tmp_path: Path
) -> None:
    """A gate the merged tree holds is charged to the merge, not excused."""
    (repository / "tests" / "held").mkdir(parents=True)
    (repository / "tests" / "held" / "fail.sh").write_text("exit 1\n", encoding="utf-8")
    _git(repository, "add", "tests/held/fail.sh")
    _git(repository, "commit", "-q", "-m", "test: seed the held gate")
    _git(repository, "push", "-q", "origin", "main")
    _land_and_review(repository, tmp_path, gate=HELD_GATE)

    report = _sweep()

    assert report["accepted"] == [], report
    refusal = next(
        entry
        for entry in report["reports"]
        if entry.get("run_id") == RUN_ID and "accepted" in entry
    )
    assert refusal["accepted"] is False
    assert refusal["gate_report"]["integrated_verdict"] != "excused"
    assert "neither the run's base revision nor the merged revision" not in str(
        refusal["reason"]
    )
    assert not ledger.runs(PROJECT, root=repository)
