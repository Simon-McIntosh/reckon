"""A clean review promotes the run it read without a coordinator command.

The promotion refusal that stops a run landing without a review exists so a
source change is read by an independent reviewer. The review's own deliverable
is a stored record scoring all six dimensions, and a record that is clean — no
blocking finding, whatever its scores — is the state a coordinator would
otherwise promote by hand. This node adds the accepting
branch: when a clean-review run is promotable, the sweep confirms the run's own
recorded gate passed, re-runs that gate against the repository's merged head,
and promotes with ``promoted_by: review-acceptance`` on the ledger row.

Both halves are asserted, because an accepting branch on its own is
indistinguishable from one that promotes everything: a run promotable with a
clean stored review is promoted with no coordinator command; a review carrying
a blocking finding is not; a run whose recorded gate was green but whose merged
tree no longer satisfies the same command is not; an implementation run whose
commit is not on the branch yet is measured at its merge candidate and landed
through the publication path a coordinator uses, which its own file asserts;
and a run of any other role whose commit is not on the branch yet is not
promoted, because acceptance merges only for an implementation and never
otherwise, so it stands down naming the commits it found off the branch.

The fixture asserts afterwards that the workstation's real crew pointer
directory is untouched, because an isolated read does not prove an isolated
write.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon import crew, ledger
from reckon.crew import recovery
from reckon.crew import review as review_module
from reckon.crew.runs import _write_json, crew_home, pointer_path
from tests.helpers.git import git as _git
from tests.helpers.landing_repository import (
    PLAN,
    PROJECT,
    _write_origin_and_checkout,
)
from tests.helpers.review import with_positive_control

RUN_ID = "r-20261002T120000000000-acceptance-target"
GATE_COMMAND = "sh gate.sh"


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
    """A committed repository whose docs directory is the project's mount.

    The checkout is seeded with a green gate (``sh gate.sh`` greps ``node.txt``
    for ``satisfied``), so the re-run at the merged head has a real command to
    execute. Each test lands its own run commit onto the same main branch, which
    is what "the run merged" means by the time acceptance runs.

    The checkout carries a bare ``origin`` and every landed commit is pushed to
    it, because acceptance asks the remote branch whether the run is merged: a
    repository with no remote has no branch to show the work on, and acceptance
    declines rather than reading the checkout's own HEAD.
    """
    assert crew_home().is_relative_to(isolated_reckon_home)
    _origin, root = _write_origin_and_checkout(tmp_path)
    (root / "gate.sh").write_text(
        '#!/bin/sh\ngrep -q "satisfied" node.txt\n', encoding="utf-8"
    )
    (root / "node.txt").write_text("satisfied\n", encoding="utf-8")
    _git(root, "add", "gate.sh", "node.txt")
    _git(root, "commit", "-q", "-m", "chore: seed the recorded gate")
    _git(root, "push", "-q", "origin", "main")
    (isolated_reckon_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}),
        encoding="utf-8",
    )
    return root


def _land_run_commit(repository: Path, *, green_gate: bool = True) -> str:
    """Land the run's deliverable on main, as a merged run leaves it.

    ``green_gate`` stays out of the signature — ``green_gate=False`` makes the
    run's own commit tighten the gate so the same command that was recorded
    green no longer passes at the merged head, which is the state the
    merged-head test measures.
    """
    (repository / "candidate.txt").write_text("delivered\n", encoding="utf-8")
    paths = ["candidate.txt"]
    if not green_gate:
        (repository / "gate.sh").write_text(
            '#!/bin/sh\ngrep -q "satisfied" node.txt '
            '&& grep -q "contract-marker" node.txt\n',
            encoding="utf-8",
        )
        paths.append("gate.sh")
    _git(repository, "add", *paths)
    _git(repository, "commit", "-q", "-m", "feat: land the run deliverable")
    # The run is merged only once the remote carries it: acceptance asks the
    # remote branch, and a commit left on local main is exactly the state it
    # refuses.
    _git(repository, "push", "-q", "origin", "main")
    return _git(repository, "rev-parse", "HEAD")


def _gate_log(tmp_path: Path) -> Path:
    log = tmp_path / "gate.log"
    log.write_text("gate ran\nEXIT=0\n", encoding="utf-8")
    return log


def _store_review(
    values: dict[str, int],
    *,
    base: str,
    head: str,
    findings: list[dict[str, str]] | None = None,
) -> None:
    """Store a review keyed to the exact revision it read.

    Keying the base/head pair explicitly keeps selection off the time-based
    reconstruction a legacy record would use, so which record the sweep selects
    cannot depend on which commit the review's timestamp happens to resolve to.
    """
    emitted = with_positive_control(
        "\n".join(
            f"SCORE {dimension}: {values[dimension]}"
            for dimension in review_module.REVIEW_DIMENSIONS
        )
    )
    record = review_module.parse_review(emitted)
    if findings:
        record["findings"] = [dict(finding) for finding in findings]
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


def _write_run(
    repository: Path,
    tmp_path: Path,
    *,
    base: str,
    commit: str,
    worktree: Path | None = None,
    role: str = "implement",
) -> None:
    manifest = tmp_path / "manifests" / f"{RUN_ID}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        "node: acceptance-target\n"
        "status: complete\n"
        f"commits: {commit}\n"
        f"changed_paths: candidate.txt\n"
        f"tests: {GATE_COMMAND}\n"
        f"test_logs:\n  - {_gate_log(tmp_path)}\n",
        encoding="utf-8",
    )
    _write_json(
        pointer_path(RUN_ID),
        {
            "run_id": RUN_ID,
            "project": PROJECT,
            "repo": str(repository),
            "worktree": str(worktree or repository),
            "base_sha": base,
            "launch": "in-harness",
            "role": role,
            "backend": "native",
            "created_at": "2026-01-01T00:00:00Z",
            "manifest_path": str(manifest),
            "node": {
                "id": "acceptance-target",
                "plan": PLAN,
                "section": "s2",
                "time_budget": "25m",
                "role": role,
                "write_paths": ["candidate.txt"],
            },
        },
    )


def _sweep() -> dict:
    """Run the reflex sweep as a hand-run caller does, with no session filter."""
    return recovery.dispatch_awaiting_reviews(
        project=PROJECT, launcher=lambda *args, **kwargs: 0
    )


def _land_and_review(
    repository: Path, tmp_path: Path, *, green_gate: bool = True
) -> None:
    base = _git(repository, "rev-parse", "HEAD")
    commit = _land_run_commit(repository, green_gate=green_gate)
    _write_run(repository, tmp_path, base=base, commit=commit)
    _store_review(
        dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20), base=base, head=commit
    )


def _land_unmerged_run(repository: Path, tmp_path: Path) -> tuple[str, str, Path]:
    """Land the run's deliverable in a tree whose commit is not on the branch.

    The checkout (``repository``) stays at the seed head, so the recorded gate
    passes there, while the run's own tree carries its commit. Acceptance must
    stand down because that commit is not an ancestor of the branch the
    checkout carries, which is the state a run sits in right after its review
    and before a coordinator merges it.

    The run's role is ``test`` rather than ``implement``: acceptance merges for
    an implementation, which it measures at the merge candidate, and this case
    is the half it does not merge for.
    """
    base = _git(repository, "rev-parse", "HEAD")
    worktree = tmp_path / "worker"
    _git(repository, "worktree", "add", "-q", "--detach", str(worktree), base)
    (worktree / "candidate.txt").write_text("delivered\n", encoding="utf-8")
    _git(worktree, "add", "candidate.txt")
    _git(worktree, "commit", "-q", "-m", "feat: unmerged run deliverable")
    commit = _git(worktree, "rev-parse", "HEAD")
    _write_run(
        repository, tmp_path, base=base, commit=commit, worktree=worktree, role="test"
    )
    _store_review(
        dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20), base=base, head=commit
    )
    return base, commit, worktree


def test_a_clean_review_promotes_its_run_without_a_coordinator(
    repository: Path, tmp_path: Path
) -> None:
    """The accepting branch: promotable + clean review + green merged gate."""
    _land_and_review(repository, tmp_path)

    report = _sweep()

    assert report["accepted"] == [RUN_ID], report
    assert not pointer_path(RUN_ID).exists()
    rows = ledger.runs(PROJECT, root=repository)
    assert [row["run_id"] for row in rows] == [RUN_ID]
    assert rows[0]["promoted_by"] == "review-acceptance"


def test_a_review_with_one_finding_does_not_promote(
    repository: Path, tmp_path: Path
) -> None:
    """A single finding returns the run to its coordinator, as before."""
    base = _git(repository, "rev-parse", "HEAD")
    commit = _land_run_commit(repository)
    _write_run(repository, tmp_path, base=base, commit=commit)
    _store_review(
        dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20),
        base=base,
        head=commit,
        findings=[{"file": "candidate.txt", "line": "1", "text": "one finding"}],
    )

    report = _sweep()

    assert report["accepted"] == []
    assert pointer_path(RUN_ID).is_file()
    assert ledger.runs(PROJECT, root=repository) == []


def test_a_gate_failing_at_the_merged_head_does_not_promote(
    repository: Path, tmp_path: Path
) -> None:
    """The recorded gate passed, but the merged tree no longer satisfies it."""
    _land_and_review(repository, tmp_path, green_gate=False)

    report = _sweep()

    assert report["accepted"] == []
    refusal = next(
        entry
        for entry in report["reports"]
        if entry.get("run_id") == RUN_ID and "accepted" in entry
    )
    assert refusal["accepted"] is False
    # The refusal is the re-run's verdict, not an earlier guard: the recorded
    # gate read green, and the same command failed on the tree that ships.
    assert refusal["gate_report"]["integrated_verdict"] == "failed"
    assert pointer_path(RUN_ID).is_file()
    assert ledger.runs(PROJECT, root=repository) == []


def test_an_unmerged_run_is_not_promoted(repository: Path, tmp_path: Path) -> None:
    """A run whose commits are not on the branch yet is not promoted.

    A run reaches acceptance right after its review, before a coordinator
    merges it; a gate re-run against a branch that lacks the change would
    verify the wrong tree and record a promotion whose commits never landed.
    Acceptance stands down and names the commits it found off the branch.
    """
    _base, commit, _worktree = _land_unmerged_run(repository, tmp_path)

    report = _sweep()

    assert report["accepted"] == []
    refusal = next(
        entry
        for entry in report["reports"]
        if entry.get("run_id") == RUN_ID and "accepted" in entry
    )
    assert refusal["accepted"] is False
    assert commit[:12] in refusal["reason"]
    assert "not on the primary branch" in refusal["reason"]
    assert refusal["unmerged_commits"] == [commit]
    assert pointer_path(RUN_ID).is_file()
    assert ledger.runs(PROJECT, root=repository) == []


def test_promoted_by_is_present_on_every_ledger_row(
    repository: Path, tmp_path: Path
) -> None:
    """The field is declared, so an absent value reads null, never missing."""
    _land_and_review(repository, tmp_path)
    _sweep()

    [row] = ledger.runs(PROJECT, root=repository)
    assert "promoted_by" in row
    assert row["promoted_by"] == "review-acceptance"


def test_a_coordinator_promoted_row_carries_a_null_promoted_by(
    repository: Path, tmp_path: Path
) -> None:
    """A row no review accepted is distinguishable from one it did."""
    base = _git(repository, "rev-parse", "HEAD")
    commit = _land_run_commit(repository)
    _write_run(repository, tmp_path, base=base, commit=commit)
    _store_review(
        dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20), base=base, head=commit
    )

    crew.complete(RUN_ID, gate="passed", commits=[commit], root=repository)

    [row] = ledger.runs(PROJECT, root=repository)
    assert row["promoted_by"] is None
