"""A completion request filed before a delivery hold is not retried.

A coordinator holds a delivered run so that it is not promoted until the hold is
released. A completion request already on file for that run was still drained by
the lander and the station sweep on every pass: each attempt was refused against
the hold, raised the run's failure duties again, and moved the pointer's phase —
so the acknowledgement a coordinator recorded against it was voided on the next
pass and the rows came back.

These cases drive one temporary crew home and repository:

* a delivered run with a completion request on file is put under a live hold;
  five lander passes and five station sweeps retried the request at base, and
  none of them does while the hold lives;
* a completion forced on the held run is refused without raising a
  ``promotion-failed`` or ``sweep-failed`` duty and without moving the phase or
  the attempt an acknowledgement records;
* the obligations show one ``run-held`` row naming the hold, and an
  acknowledgement of it is still in force after the ten passes;
* releasing the hold lets the next pass take the request.

The negative control is the base revision: the request is retried on the first
lander pass, which raises ``promotion-failed`` and moves the pointer's phase, so
the acknowledgement no longer matches the run.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import obligations as obligations_module
from reckon.crew import promotion, resume, resumption, runs
from reckon.crew import review as review_module
from reckon.crew.promotion_requests import (
    REQUESTED,
    WAITING,
    PromotionRequests,
    PromotionService,
    read_promotion,
    request_promotion,
)
from tests.helpers.git import git as _git

PROJECT = "held-delivery-fixture"
SESSION = "held-delivery-session"
PLAN = "held-delivery-plan"
RUN = "r-held-delivery-completion"
HOLD_REASON = "the coordinator merges these together after the lead approves"


def _commit(repository: Path, name: str, body: str) -> str:
    (repository / name).parent.mkdir(parents=True, exist_ok=True)
    (repository / name).write_text(body, encoding="utf-8")
    _git(repository, "add", name)
    _git(repository, "commit", "-q", "-m", f"test: {body.strip()}")
    return _git(repository, "rev-parse", "HEAD")


@pytest.fixture()
def delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """One delivered run with a completion request on file."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(config_home / "mounts.json"))
    monkeypatch.delenv("RECKON_SESSION_ID", raising=False)
    monkeypatch.delenv("RECKON_CREW_SESSION", raising=False)
    root = tmp_path / "repo"
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
    ):
        _git(root, *arguments)
    base = _commit(root, "seed.txt", "seed\n")
    # The run works in its own tree on its own branch, and the landing checkout
    # stays on the primary branch: a delivery reachable from the primary branch
    # reads as a landing that already finished, and the request would settle
    # whether it was held or not.
    tree = tmp_path / "run-tree"
    _git(root, "worktree", "add", "-q", "-b", "delivery", str(tree))
    head = _commit(tree, "work.txt", "work\n")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    manifest = tmp_path / "manifests" / f"{RUN}.md"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        f"node: delivered\nstatus: complete\ncommits: [{head}]\n",
        encoding="utf-8",
    )
    runs._write_json(
        runs.pointer_path(RUN),
        {
            "run_id": RUN,
            "project": PROJECT,
            "session": SESSION,
            "repo": str(root),
            "worktree": str(tree),
            "base_sha": base,
            "process_alive": False,
            "launch": "in-harness",
            "role": "implement",
            "phase": "complete",
            "attempt": 3,
            "manifest_path": str(manifest),
            "node": {
                "id": "delivered",
                "plan": PLAN,
                "section": "s1",
                "write_paths": ["work.txt"],
            },
        },
    )
    emitted = "\n".join(
        f"SCORE {dimension}: 20" for dimension in review_module.REVIEW_DIMENSIONS
    )
    record = review_module.parse_review(emitted)
    record.update(
        {
            "project": PROJECT,
            "reviewed_run_id": RUN,
            "review_run_id": f"review-of-{RUN}",
            "reviewed_base_plan": PLAN,
            "reviewed_base_sha": base,
            "reviewed_head_sha": head,
        }
    )
    review_module.store_review(record)
    # A completion request is filed first, then the run is held: this is the
    # order the delivery defect was reported: an existing request and a hold
    # taken after it.
    request_promotion(RUN, kind="complete", options={"gate": "passed"})
    resume.hold_delivery(RUN, HOLD_REASON, by="coordinator", session=SESSION)
    monkeypatch.setattr(obligations_module, "_utc_now", lambda: datetime.now(UTC))
    return {"repo": root, "tree": tree, "base": base, "head": head}


def _state() -> dict:
    pointer = runs.read_pointer(RUN)
    return {"phase": str(pointer.get("phase") or ""), "attempt": pointer.get("attempt")}


def _lander_pass(execute, calls: list[str]) -> list[str]:
    """One lander pass, draining at most the request this fixture filed."""
    service = PromotionService(width=1, execute=execute)

    def wrapped(request):
        calls.append(str(request.get("run_id") or ""))
        return execute(request)

    service.execute = wrapped
    launched = service.tick()
    service.settle(timeout=60)
    return launched


def _station_sweep() -> dict:
    return resumption.sweep(
        PROJECT,
        session=SESSION,
        launcher=lambda *_args, **_kwargs: 0,
        promotions=PromotionRequests(),
    )


def _refusing_execute(_request):
    return {
        "ok": False,
        "promoted": False,
        "reason": f"the delivery is held by coordinator: {HOLD_REASON}",
    }


def _acknowledge() -> str:
    until = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    runs.record_run_acknowledgement(
        RUN,
        "the coordinator is still judging the delivery",
        until,
        session=SESSION,
    )
    return until


def _rows() -> list[dict]:
    view = obligations_module.obligations(PROJECT, SESSION)
    return [
        item for item in view["obligations"] if str(item.get("run_id") or "") == RUN
    ]


def test_a_request_filed_before_a_hold_is_never_retried(delivery) -> None:
    """Ten passes leave the request, the phase and the acknowledgement alone."""
    assert read_promotion(RUN).get("phase") == REQUESTED
    before = _state()

    rows = _rows()

    until = _acknowledge()
    calls: list[str] = []
    for _ in range(5):
        _lander_pass(_refusing_execute, calls)
        _station_sweep()

    after = _state()
    pushed = runs.read_pointer(RUN)

    assert calls == [], f"the held request was retried: {calls}"
    assert after == before, f"the passes moved the run: {before} -> {after}"
    assert [row["kind"] for row in rows] == ["run-held"], rows
    assert HOLD_REASON in rows[0]["reason"], rows[0]["reason"]
    queued = read_promotion(RUN)
    assert queued.get("phase") in {REQUESTED, WAITING}, queued
    assert not queued.get("error"), queued
    deferred = runs.run_acknowledgement(pushed)
    assert deferred is not None, "the acknowledgement was voided by the passes"
    assert deferred.get("until") == until, deferred
    assert [row["kind"] for row in _rows()] == [], _rows()

    resume.release_hold(RUN, "the lead approved the merge", by="coordinator")

    released: list[str] = []
    _lander_pass(lambda _request: {"ok": True, "promoted": True}, released)
    assert released == [RUN], f"the released request was not taken: {released}"


def test_a_completion_forced_on_a_held_run_is_refused(delivery) -> None:
    """The completion path refuses without a duty and without moving the run."""
    before = _state()

    dry = promotion.complete_dry_run(RUN, gate="passed")
    assert dry.get("held") is True, dry
    assert dry.get("promoted") is False, dry

    forced = promotion.complete(RUN, gate="passed")
    assert forced.get("held") is True, forced
    assert forced.get("ok") is False, forced

    after = _state()
    kinds = [str(row.get("kind") or "") for row in _rows()]
    assert after == before, f"the forced completion moved the run: {before} -> {after}"
    assert read_promotion(RUN).get("phase") == REQUESTED, read_promotion(RUN)
    assert "promotion-failed" not in kinds, kinds
    assert "sweep-failed" not in kinds, kinds
