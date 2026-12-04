"""A launched run's record keeps the steering it launched with.

A queued request's priority bump, its hold and the digest of an edit made while
it waited live on the live request pointer, which is removed when the run
launches. These cases drive the four steering verbs against a single queued
pointer, take the snapshot a launch records, and prove the promoted row reports
all three measures -- and that a run queued and left alone records that it was
not steered. Section 14's instrument reads the same three from those rows,
rather than only from the queue as it stands.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon import ledger
from reckon.crew import drain_measure, queue_edit, runs

#: The row field the launch steering is kept under. Spelled here rather than
#: imported so the base revision, which has no such field, still collects this
#: module and fails its first case on the absent record rather than at import.
STEERING_KEY = "steering"

PROJECT = "example"
RUN_ID = "r-steered-request"
PLAIN_RUN_ID = "r-unsteered-request"

CONFIG = {
    "default_backend": "local-lane",
    "local_backend": "local-lane",
    "backends": {
        "local-lane": {
            "launch": "cli",
            "command": "true",
            "model": "local-model",
            "effort": "medium",
            "sandbox": "worktree-full",
            "time_budget": "25m",
        }
    },
    "roles": {"implement": {}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}


@pytest.fixture()
def crew_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated crew home, and a flight config that bounds no priority."""
    home = tmp_path / "config"
    for name in ("crew/live", "crew/locks", "crew/runs"):
        (home / name).mkdir(parents=True)
    monkeypatch.setenv("RECKON_HOME", str(home))

    import reckon.crew_dispatch_commands as dispatch_commands

    monkeypatch.setattr(
        dispatch_commands,
        "_resolved_flight",
        lambda *_args, **_kwargs: json.loads(json.dumps(CONFIG)),
    )
    return home


def _node(manifest: Path) -> dict:
    return {
        "id": "queued-steering",
        "goal": "Launch a steered request.",
        "plan": "example-plan",
        "section": "s46",
        "role": "implement",
        "spec_level": "guided",
        "done_when": "pytest reports one passing launch steering check",
        "write_paths": ["src/queue.py"],
        "time_budget": "20m",
        "manifest_path": str(manifest),
        "negative_control": "none: this queued request writes no test",
    }


def _write_request(home: Path, run_id: str, *, brief_sha256: str = "") -> dict:
    manifest = home / "crew" / "runs" / run_id / "manifest.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    node = _node(manifest)
    if brief_sha256:
        node["brief_sha256"] = brief_sha256
    record = {
        "run_id": run_id,
        "project": PROJECT,
        "session": "owner",
        "backend": "local-lane",
        "phase": "queued",
        "queued_at": datetime.now(UTC).isoformat(),
        "node": node,
        "dispatch_options": {"locked_decisions": []},
    }
    runs._write_json(runs.pointer_path(run_id), record)
    return record


def _snapshot_and_launch(run_id: str) -> dict:
    """Take the launch snapshot and stamp the pointer, as a launch does."""
    from reckon import run_record

    pointer = runs.read_pointer(run_id)
    compose = getattr(run_record, "steering_from_request", None)
    block = compose(pointer, node_definition=pointer.get("node")) if compose else {}
    pointer[STEERING_KEY] = block
    pointer["admit_request"] = json.loads(json.dumps(pointer))
    pointer["phase"] = "running"
    runs._write_json(runs.pointer_path(run_id), pointer)
    return block


def _record(run_id: str) -> dict:
    return ledger.build_record(
        run_id=run_id,
        plan="example-plan",
        node="queued-steering",
        gate="not-run",
    )


def test_a_steered_request_launches_with_its_measure_on_the_record(
    crew_home: Path, tmp_path: Path
) -> None:
    _write_request(crew_home, RUN_ID)

    override = queue_edit.reprioritise(RUN_ID, 5, reason="urgent")
    assert override["priority_override"] == 5

    queue_edit.hold(RUN_ID, reason="awaiting review")
    # Backdate the hold's start so the span is whole seconds rather than the
    # microseconds between two calls inside one process.
    held = runs.read_pointer(RUN_ID)
    start = (datetime.now(UTC) - timedelta(seconds=90)).replace(microsecond=0)
    held["queue_hold"]["started_at"] = start.isoformat()
    runs._write_json(runs.pointer_path(RUN_ID), held)

    queue_edit.release(RUN_ID, reason="review answered")

    edited_text = "// the edited steering\n"
    edited_digest = hashlib.sha256(edited_text.encode("utf-8")).hexdigest()
    source = tmp_path / "edited-steering.md"
    source.write_text(edited_text, encoding="utf-8")
    queue_edit.edit(RUN_ID, steering_path_source=str(source))

    assert runs.read_pointer(RUN_ID)["node"]["brief_sha256"] == edited_digest

    block = _snapshot_and_launch(RUN_ID)
    row = _record(RUN_ID)
    steering = row[STEERING_KEY]

    assert steering["steered"] is True
    assert steering["priority_override"] == 5
    assert steering["priority_override_set_at"] == block["priority_override_set_at"]
    assert steering["priority_override_set_at"] is not None

    assert steering["held"] is True
    assert steering["hold_started_at"] == start.isoformat()
    assert steering["hold_ended_at"] is not None
    assert steering["held_seconds"] >= 80

    assert steering["edited"] is True
    assert steering["launch_text_sha256"] == edited_digest


def test_an_unsteered_request_records_that_it_was_not_steered(
    crew_home: Path,
) -> None:
    plain_digest = hashlib.sha256(b"plain brief").hexdigest()
    _write_request(crew_home, PLAIN_RUN_ID, brief_sha256=plain_digest)

    block = _snapshot_and_launch(PLAIN_RUN_ID)
    assert block["steered"] is False

    row = _record(PLAIN_RUN_ID)
    steering = row[STEERING_KEY]
    assert steering["steered"] is False
    assert steering["priority_override"] is None
    assert steering["held"] is False
    assert steering["edited"] is False
    # The text it launched on is still recorded, so "not steered" is a claim
    # about the verbs, not a gap in the record.
    assert steering["launch_text_sha256"] == plain_digest


def test_the_drain_measure_reads_all_three_from_the_records(
    crew_home: Path, tmp_path: Path
) -> None:
    _write_request(crew_home, RUN_ID)
    queue_edit.reprioritise(RUN_ID, 3, reason="urgent")
    queue_edit.hold(RUN_ID, reason="awaiting review")
    queue_edit.release(RUN_ID)
    edited_text = "// edited steering for the measure\n"
    source = tmp_path / "edited.md"
    source.write_text(edited_text, encoding="utf-8")
    queue_edit.edit(RUN_ID, steering_path_source=str(source))
    _snapshot_and_launch(RUN_ID)

    plain_digest = hashlib.sha256(b"plain brief").hexdigest()
    _write_request(crew_home, PLAIN_RUN_ID, brief_sha256=plain_digest)
    _snapshot_and_launch(PLAIN_RUN_ID)

    steered_row = _record(RUN_ID)
    plain_row = _record(PLAIN_RUN_ID)

    bumped = drain_measure.measure_bumped_priority([steered_row, plain_row])
    assert bumped["status"] == "measured"
    assert bumped["bumped"] == 1

    held = drain_measure.measure_held_launch([steered_row, plain_row])
    assert held["status"] == "measured"
    assert held["held"] == 1

    edited = drain_measure.measure_edited_digest([steered_row, plain_row])
    assert edited["status"] == "measured"
    assert edited["edited"] == 1
    assert (
        hashlib.sha256(edited_text.encode("utf-8")).hexdigest()
        in edited["launched_text_sha256"]
    )

    report = drain_measure.measure_drain(runs=[steered_row, plain_row], passes=[])
    assert report["bumped_priority"]["bumped"] == 1
    assert report["held_launch"]["held"] == 1
    assert report["edited_digest"]["edited"] == 1


def test_a_live_pointer_counts_an_edit_by_its_stamp(crew_home: Path) -> None:
    _write_request(crew_home, RUN_ID)
    assert (
        drain_measure.measure_live_interventions([runs.read_pointer(RUN_ID)])["edited"]
        == 0
    )

    queue_edit.edit(
        RUN_ID, done_when="pytest reports one passing launch steering check"
    )

    live = drain_measure.measure_live_interventions([runs.read_pointer(RUN_ID)])
    assert live["edited"] == 1
