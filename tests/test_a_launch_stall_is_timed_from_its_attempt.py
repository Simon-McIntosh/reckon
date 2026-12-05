"""A launch stall is timed from the newest launch attempt.

A coordinator's obligations reported a coordinator's run as "stuck: stalled at
the launch stage for 596290s" — 6.9 days — on 2026-11-30 at 03:39Z. The request
had been queued on 23 November and had launched that morning; its pid was alive
and its stream had been written within the minute. The figure was counted from
``queued_at``, so every long-queued request read as stuck from the moment it
moved. A stall figure that survives a launch tells a coordinator to reprioritise
a request the lane is already running.

These cases build three requests queued seven days ago and read them through the
view a coordinator reads: one launched ten minutes ago and working, one whose
launch attempt started thirty minutes ago and left no worker, and one never
attempted. The working run owes no stall at all. The stuck one reports how long
its own attempt has been without a worker, not how long it queued first. The
unattempted one is simply waiting, and says so in the queue's own words.

The negative control is this file at the revision before the change: the working
run then reports a launch stall of about seven days, because the stall is timed
from the instant the request was queued rather than from the attempt that
followed.

The fixture writes the run records directly, as the launcher and the admission
pass leave them, and calls the derivation every coordinator reads.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import obligations, queue_admission, recovery, runs
from reckon.crew.runs import _write_json, pointer_path, runs_dir
from tests.conftest import real_store_home, real_store_is_not_a_fixture_target

#: A launching host this one cannot be, so the stored liveness reading is kept
#: rather than probed against this host's process table.
FOREIGN_HOST = "a-login-node-that-is-not-this-one"

PROJECT = "launch-stall-fixture"
SESSION = "launch-stall-session"
WORKING = "r-launch-working"
STUCK = "r-launch-stuck"
UNATTEMPTED = "r-launch-unattempted"
RESUMED = "r-launch-resumed"

SEVEN_DAYS = 7 * 24 * 3600
#: Eleven minutes: the admissible age a pass records for a waiting request.
WAITED_SECONDS = 11 * 60
#: The working run launched ten minutes ago; the stuck one thirty.
WORKING_ATTEMPT_SECONDS = 10 * 60
STUCK_ATTEMPT_SECONDS = 30 * 60
STUCK_AGE_SECONDS = 30 * 60


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pointer(
    run_id: str,
    *,
    attempt_seconds_ago: int | None = None,
    with_worker: bool = False,
) -> dict:
    """One request queued seven days ago, optionally with a launch attempt.

    Every request carries the queue stamp that made it read as stalled. A
    request whose launch was attempted carries the launch clock the launcher
    composes on the pointer before it spawns anything; the working one carries a
    live pid and the worker's own manifest and stream, which is what makes it
    read as a run rather than a wait.
    """
    now = datetime.now(UTC)
    queued_at = now - timedelta(seconds=SEVEN_DAYS)
    directory = runs_dir() / run_id
    directory.mkdir(parents=True, exist_ok=True)
    record = {
        "run_id": run_id,
        "project": PROJECT,
        "repo": str(runs_dir()),
        "worktree": str(runs_dir() / f"{run_id}-tree"),
        "launch": "cli",
        "argv": ["codex", "exec"],
        "backend": "codex",
        "role": "implement",
        "session": SESSION,
        "session_id": SESSION,
        "created_at": _iso(queued_at),
        "queued_at": _iso(queued_at),
        "phase": queue_admission.QUEUED_PHASE,
        "log_path": str(directory / "stream.jsonl"),
        "stderr_path": str(directory / "stderr.log"),
        "manifest_path": str(directory / "manifest.md"),
        "node": {
            "id": run_id,
            "plan": "a-launch-stall-is-timed-from-its-attempt",
            "section": "list-a-launch-stall-from-its-attempt",
            "time_budget": "60m",
            "write_paths": [],
        },
    }
    if attempt_seconds_ago is not None:
        record["attempt"] = 1
        record["attempt_started_at"] = (
            now - timedelta(seconds=attempt_seconds_ago)
        ).isoformat()
    if with_worker:
        # A foreign launching host keeps the stored liveness reading rather
        # than probing this host's process table, so the fixture needs no live
        # pid and does not depend on which machine runs the suite.
        record["launcher_host"] = FOREIGN_HOST
        record["process_alive"] = True
        Path(record["manifest_path"]).write_text(
            f"---\nnode: {run_id}\nstatus: running\n---\n\nworking\n",
            encoding="utf-8",
        )
        Path(record["log_path"]).write_text(
            json.dumps({"type": "assistant", "text": "still working"}) + "\n",
            encoding="utf-8",
        )
    _write_json(pointer_path(run_id), record)
    return record


def _write_stall_log(*run_ids: str, age_seconds: int = SEVEN_DAYS) -> None:
    """One admission pass's record: a stall for each named request."""
    path = runs.crew_home() / queue_admission.ADMISSION_VERDICT_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "at": datetime.now(UTC).isoformat(),
        "pointers": [
            {
                "run_id": run_id,
                "verdict": queue_admission.STALL_VERDICT,
                "stage": "launch",
                "stage_seconds": 12.5,
                "age_seconds": float(age_seconds),
            }
            for run_id in run_ids
        ],
    }
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")


@pytest.fixture(autouse=True)
def _the_real_pointer_directory_is_untouched() -> None:
    """No case may reach the workstation's own live-pointer directory."""
    real_store = real_store_home()
    real_store_is_not_a_fixture_target(runs.crew_home())
    mine = [
        real_store / "crew" / "live" / f"{run_id}.json"
        for run_id in (WORKING, STUCK, UNATTEMPTED, RESUMED)
    ]

    assert not any(path.exists() for path in mine)
    yield
    assert not any(path.exists() for path in mine)


def _duties() -> list[dict]:
    return obligations.obligations(PROJECT, SESSION)["obligations"]


def _duties_for(run_id: str) -> list[dict]:
    return [item for item in _duties() if item.get("run_id") == run_id]


def _stall_text(item: dict) -> str:
    return " ".join(
        str(item.get(key) or "") for key in ("reason", "next_command", "detail")
    ).lower()


def test_a_working_run_owes_no_launch_stall() -> None:
    """A request that launched ten minutes ago and is working is not stalled."""
    _pointer(WORKING, attempt_seconds_ago=WORKING_ATTEMPT_SECONDS, with_worker=True)
    # The stall the pass recorded before this request ever launched.
    _write_stall_log(WORKING)

    duties = _duties_for(WORKING)

    # A working run owes no duty at all: nothing the lane already runs is
    # waiting on a coordinator. At the base revision this same request is a
    # stalled row aged from the day it was queued.
    assert duties == [], duties


def test_a_stuck_attempt_is_timed_from_the_brief_attempt() -> None:
    """A launch attempt thirty minutes old with no worker is 1800s stalled."""
    _pointer(STUCK, attempt_seconds_ago=STUCK_ATTEMPT_SECONDS)
    _write_stall_log(STUCK)

    duties = _duties_for(STUCK)

    assert len(duties) == 1, duties
    item = duties[0]
    assert item["kind"] == obligations.STALLED_RUN_DUTY_KIND, item
    # About 1800 s: the time since the attempt, not the seven days in the queue.
    assert abs(item["age_seconds"] - STUCK_AGE_SECONDS) <= 5, item
    assert item["stage"] == "launch", item


def test_a_request_never_attempted_reports_a_queue_wait() -> None:
    """A request nothing ever tried to launch is waiting, and says so."""
    _pointer(UNATTEMPTED)

    duties = _duties_for(UNATTEMPTED)

    assert len(duties) == 1, duties
    item = duties[0]
    assert item["kind"] == obligations.QUEUED_RUN_DUTY_KIND, item
    assert item["age_seconds"] >= SEVEN_DAYS - 60, item
    text = _stall_text(item)
    assert "stalled" not in text, item
    assert "wait" in text, item


def test_a_resumed_run_is_timed_from_the_attempt_it_is_on() -> None:
    """A resume publishes the attempt now running beside the pointer.

    The resume writes the attempt record before its supervisor rewrites the
    pointer, so the pointer still dates the attempt that already ended. The
    record beside the run is the live one, and an attempt thirty minutes old
    with no worker is 1800s stalled, not seven days.
    """
    _pointer(RESUMED, attempt_seconds_ago=SEVEN_DAYS)
    (runs.run_dir(RESUMED) / recovery.ATTEMPT_RECORD_NAME).write_text(
        json.dumps(
            {
                "attempt_started_at": (
                    datetime.now(UTC) - timedelta(seconds=STUCK_ATTEMPT_SECONDS)
                ).isoformat()
            }
        ),
        encoding="utf-8",
    )
    _write_stall_log(RESUMED)

    duties = _duties_for(RESUMED)

    assert len(duties) == 1, duties
    item = duties[0]
    assert item["kind"] == obligations.STALLED_RUN_DUTY_KIND, item
    assert abs(item["age_seconds"] - STUCK_AGE_SECONDS) <= 5, item


def test_a_prepared_request_keeps_the_pass_admissible_age() -> None:
    """A queued request's own attempt record is preparation, not a launch.

    Dispatch preparation writes the attempt record into the run directory
    before the request has been launched, so its stamp is the moment the
    request was stored. Reading it as a launch clock would replace the pass's
    admissible age with the seconds since the request was queued.
    """
    _pointer(UNATTEMPTED)
    (runs.run_dir(UNATTEMPTED) / recovery.ATTEMPT_RECORD_NAME).write_text(
        json.dumps({"attempt_started_at": datetime.now(UTC).isoformat()}),
        encoding="utf-8",
    )
    # The pass recorded the wait it actually measured, eleven minutes.
    _write_stall_log(UNATTEMPTED, age_seconds=WAITED_SECONDS)

    duties = _duties_for(UNATTEMPTED)

    assert len(duties) == 1, duties
    item = duties[0]
    assert item["kind"] == obligations.STALLED_RUN_DUTY_KIND, item
    assert item["age_seconds"] >= WAITED_SECONDS, item
    assert item["age_seconds"] != 0, item


def test_the_three_requests_read_differently_from_one_view() -> None:
    """One build tells the three apart: working, stuck and waiting."""
    _pointer(WORKING, attempt_seconds_ago=WORKING_ATTEMPT_SECONDS, with_worker=True)
    _pointer(STUCK, attempt_seconds_ago=STUCK_ATTEMPT_SECONDS)
    _pointer(UNATTEMPTED)
    _write_stall_log(WORKING, STUCK)

    kinds = {
        run_id: [item["kind"] for item in _duties_for(run_id)]
        for run_id in (WORKING, STUCK, UNATTEMPTED, RESUMED)
    }

    assert obligations.STALLED_RUN_DUTY_KIND not in kinds[WORKING], kinds
    assert kinds[STUCK] == [obligations.STALLED_RUN_DUTY_KIND], kinds
    assert kinds[UNATTEMPTED] == [obligations.QUEUED_RUN_DUTY_KIND], kinds
