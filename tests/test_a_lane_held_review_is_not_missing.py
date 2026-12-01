"""A review the lane wrote as a queued request is not reported missing.

The reflex composes a review of a delivered run's head and dispatches it. When
the lane has no seat to sell, or an admission pass parks the request on a gate
before any worker is started, the dispatch is stored as a queued request: a
pointer carrying the review's composed node — including the record paths it was
granted inside the reviewed run's own directory — and the lane launches it when
a slot frees.

The obligations view has to read that request as the wait it is. Nothing is
running yet, so the review store holds no record for the head and the run would
otherwise read ``review-missing``: a duty naming a dispatch the coordinator
already made, sending it to inspect a reflex that did its job. The wait is a
queue wait whether the request stands in the lane's order, is parked on a gate,
or is waiting on an upstream its section names, so every one of those readings
must reach the same duty.
"""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import recovery, runs
from reckon.crew import review as review_module
from tests.helpers.git import git as _git

obligations_module = importlib.import_module("reckon.crew.obligations")

PROJECT = "lane-held-review-fixture"
SESSION = "coordinator-fixture"
REVIEWED_RUN = "run-delivered-awaiting-review"
REVIEWED_NODE = "queued-work-needs-no-workaround-s74"
DELIVERED_AT = datetime(2026, 12, 1, 0, 30, 48, tzinfo=UTC)
#: The instant the refused answer was read: 12m 21s after the run delivered,
#: which is the overdue figure that answer printed.
OBSERVED_AT = DELIVERED_AT + timedelta(minutes=12, seconds=21)


@pytest.fixture()
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    root = tmp_path / "repo"
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
        ("add", "seed.txt"),
        ("commit", "-q", "-m", "test: seed lane-held review fixture"),
    ):
        _git(root, *arguments)
    (config_home / "mounts.json").write_text(json.dumps({PROJECT: str(root / "docs")}))
    monkeypatch.setattr(obligations_module, "_utc_now", lambda: OBSERVED_AT)
    monkeypatch.setattr(
        runs, "drain", lambda *_args, **_kwargs: {"unreconciled_runs": 0}
    )
    return root


def _write_delivered_run(repository: Path, tmp_path: Path, *, head: str) -> None:
    """Record one complete, unreviewed run whose tree is at ``head``."""
    manifest = tmp_path / "manifests" / f"{REVIEWED_RUN}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        f"node: {REVIEWED_NODE}\nstatus: complete\ncommits: [{head}]\n",
        encoding="utf-8",
    )
    pointer = {
        "run_id": REVIEWED_RUN,
        "project": PROJECT,
        "session": SESSION,
        "repo": str(repository),
        "worktree": str(repository),
        "base_sha": head,
        "process_alive": False,
        "launch": "in-harness",
        "role": "implement",
        "manifest_path": str(manifest),
        "node": {
            "id": REVIEWED_NODE,
            "plan": "fixture-plan",
            "section": "fixture-section",
            "time_budget": "20m",
            "write_paths": ["seed.txt"],
        },
    }
    runs._write_json(runs.pointer_path(REVIEWED_RUN), pointer)


def _queue_review(
    *,
    review_run_id: str,
    reviewed_run_id: str,
    head: str,
    phase: str,
    queued_at: datetime,
    held: bool = False,
) -> dict:
    """Store the queued request the lane made of this run's review.

    The node and its write paths are the ones the reflex composes: a run review
    is granted its record paths inside the reviewed run's own directory, the
    head-keyed spelling named, so the record it delivers lands where its fence
    reaches and where every reader resolves it. ``phase`` is the queue phase
    the request is in at the read: the lane's own order (``queued``), a gate
    that parked it (``held``), or an upstream its section names.
    """
    record_directory = review_module.run_review_record_directory(
        runs.runs_dir() / reviewed_run_id
    )
    pointer = {
        "run_id": review_run_id,
        "project": PROJECT,
        "session": SESSION,
        "phase": phase,
        "backend": "local",
        "local": True,
        "launch": "cli",
        "queued_at": queued_at.isoformat(),
        "created_at": queued_at.isoformat(),
        "reason": "the lane had no seat for this review; the request waits",
        "dispatch_options": {"project": PROJECT, "session": SESSION},
        "node": {
            "id": f"review-of-{REVIEWED_NODE}-{head[:12]}",
            "plan": "fixture-plan",
            "section": "fixture-section",
            "role": "review",
            "time_budget": "20m",
            "write_paths": review_module.run_review_record_paths(
                record_directory.parent,
                reviewed_run_id,
                reviewed_head_sha=head,
            ),
        },
    }
    if held:
        pointer["queue_hold"] = {
            "prior_phase": "queued",
            "started_at": queued_at.isoformat(),
            "reason": "plan-review-owed",
            "detail": "the plan this request reads carries no stored review",
            "automatic": True,
        }
    runs._write_json(runs.pointer_path(review_run_id), pointer)
    return pointer


def _duty_kinds(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    row = recovery.classify_pointer(
        runs.read_pointer(REVIEWED_RUN), now_seconds=OBSERVED_AT.timestamp()
    )
    assert row["classification"] == "scoring"
    monkeypatch.setattr(obligations_module, "_classified_rows", lambda _project: [row])
    result = obligations_module.obligations(PROJECT, SESSION)
    return [item["kind"] for item in result["obligations"] if "head" in item]


def _review_duty(monkeypatch: pytest.MonkeyPatch) -> dict:
    row = recovery.classify_pointer(
        runs.read_pointer(REVIEWED_RUN), now_seconds=OBSERVED_AT.timestamp()
    )
    monkeypatch.setattr(obligations_module, "_classified_rows", lambda _project: [row])
    result = obligations_module.obligations(PROJECT, SESSION)
    duties = [item for item in result["obligations"] if "head" in item]
    assert len(duties) == 1, result["obligations"]
    return duties[0]


def test_a_review_with_no_request_is_missing_once_overdue(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control: with no dispatch made at all, the run owes its review."""
    head = _git(repository, "rev-parse")
    _write_delivered_run(repository, tmp_path, head=head)

    assert _duty_kinds(monkeypatch) == ["review-missing"]


@pytest.mark.parametrize(
    "phase,held",
    [("queued", False), ("held", True), ("awaiting-upstream", False)],
)
def test_a_lane_held_review_is_not_missing(
    repository: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    held: bool,
) -> None:
    """The recorded case: review dispatched three seconds after delivery, held.

    The request exists and no worker has started it, so the run must read a
    waiting review rather than an absent one, whatever phase the queue holds
    the request in.
    """
    head = _git(repository, "rev-parse")
    _write_delivered_run(repository, tmp_path, head=head)
    _queue_review(
        review_run_id="r-lane-held-review",
        reviewed_run_id=REVIEWED_RUN,
        head=head,
        phase=phase,
        queued_at=DELIVERED_AT + timedelta(seconds=3),
        held=held,
    )

    assert _duty_kinds(monkeypatch) == ["review-queued"]


def test_a_held_request_names_the_wait_it_is_in(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parked request's sentence names its hold, not an admission place.

    It stands in no admission order, so reporting a queue position would tell
    the coordinator to expect a slot that nothing is counting down.
    """
    head = _git(repository, "rev-parse")
    _write_delivered_run(repository, tmp_path, head=head)
    _queue_review(
        review_run_id="r-lane-held-review",
        reviewed_run_id=REVIEWED_RUN,
        head=head,
        phase="held",
        queued_at=DELIVERED_AT + timedelta(seconds=3),
        held=True,
    )

    duty = _review_duty(monkeypatch)

    assert duty["kind"] == "review-queued"
    assert "phase: held" in duty["next_command"]
    assert "awaiting a lane slot" not in duty["next_command"]


def test_removing_the_held_request_returns_review_missing(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reading tracks the request: it is the request that settles the duty."""
    head = _git(repository, "rev-parse")
    _write_delivered_run(repository, tmp_path, head=head)
    _queue_review(
        review_run_id="r-lane-held-review",
        reviewed_run_id=REVIEWED_RUN,
        head=head,
        phase="held",
        queued_at=DELIVERED_AT + timedelta(seconds=3),
        held=True,
    )
    assert _duty_kinds(monkeypatch) == ["review-queued"]

    runs.pointer_path("r-lane-held-review").unlink()

    assert _duty_kinds(monkeypatch) == ["review-missing"]


def test_a_held_review_of_another_run_leaves_this_one_missing(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A waiting review settles the run it was composed for, and no other."""
    head = _git(repository, "rev-parse")
    _write_delivered_run(repository, tmp_path, head=head)
    _queue_review(
        review_run_id="r-other-review",
        reviewed_run_id="some-other-run",
        head=head,
        phase="held",
        queued_at=DELIVERED_AT + timedelta(seconds=3),
        held=True,
    )

    assert _duty_kinds(monkeypatch) == ["review-missing"]
