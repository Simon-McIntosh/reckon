"""A coordinator can have a held run reviewed by asking for the review by name.

A delivery hold keeps a run from landing, and the reflex composes no review
while it stands, because a hold usually means a correction is on its way. A
coordinator also holds a run to stop the lander merging it before a hand merge
is approved, and then needs a review of the head it holds: the explicit run
review was refused with the reflex's reason, so the held head could be neither
reviewed nor landed. An explicit review now composes for a held run, the reflex
still defers it, and the hold still stands.
"""

from __future__ import annotations

import os

import pytest

from reckon.crew import recovery, resume, runs
from tests.test_a_held_head_is_not_reviewed import (  # noqa: F401
    CONFIG,
    PROJECT,
    SESSION,
    _drive_reflex,
    _git,
    _write_run,
    dispatch_module,
    world,
)


def _ask_for_review(scene: dict, monkeypatch: pytest.MonkeyPatch, created: list):
    repo = scene["repo"]
    worktrees = scene["tmp"] / "worktrees"

    def prepare(_repo, session, worker, base):
        path = worktrees / str(session) / str(worker)
        path.mkdir(parents=True, exist_ok=True)
        created.append(str(path))
        return {
            "path": str(path),
            "base": base,
            "base_sha": _git(repo, "rev-parse", "HEAD"),
        }

    monkeypatch.setattr(dispatch_module, "_create_worktree", prepare)
    from reckon.crew import review as review_module

    try:
        with runs.follower_claim(PROJECT, SESSION, delivery="stream"):
            return review_module.compose_run_review(
                str(scene["run_id"]),
                config=CONFIG,
                launcher=lambda *a, **extra: os.getpid(),
            )
    finally:
        from reckon import crew

        if crew.watch_state(PROJECT)["watcher_live"]:
            recovery.unwatch(PROJECT)


def test_an_explicit_review_of_a_held_run_composes_and_the_hold_stands(
    world: dict,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    run_id = "r-held-for-a-hand-merge"
    world["run_id"] = run_id
    _write_run(world, run_id=run_id, head=world["delivered"])
    resume.hold_delivery(run_id, "held for a hand merge the lead approves")

    # The reflex still defers the held run.
    deferred: list = []
    reflex = _drive_reflex(world, monkeypatch=monkeypatch, created=deferred)
    assert reflex["dispatched"] is False and reflex.get("held") is True
    assert deferred == []

    created: list = []
    report = _ask_for_review(world, monkeypatch, created)
    assert report["dispatched"] is True, report.get("reason")
    assert len(created) == 1
    recorded = runs.read_pointer(run_id)["review_dispatch"]
    assert recovery.same_revision(str(recorded["head"]), world["delivered"])
    # The review does not release the hold: the run still may not land.
    assert resume.delivery_hold(runs.read_pointer(run_id)) is not None
