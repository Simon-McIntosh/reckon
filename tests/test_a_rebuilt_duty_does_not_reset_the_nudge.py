"""Rebuilt observations retain the run-and-cause identity of an owed set."""

import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from reckon import crew_follow_commands as follow
from reckon.crew import harness_sessions, obligations

ORIGIN = datetime(2026, 1, 1, tzinfo=UTC)
PROJECT = "rebuilt-duty-fixture"


def sweep_duty(seconds, *, run="failed-run", kind="sweep-failed"):
    return {
        "kind": kind,
        "run_id": run,
        "age_seconds": 0,
        "created_at": (ORIGIN + timedelta(seconds=seconds)).isoformat(),
        "detail": "station sweep failed: unreadable run record",
        "next_command": f"reckon crew observe --run {run}",
    }


@pytest.fixture
def pane(monkeypatch, isolated_reckon_home):
    monkeypatch.setattr(follow._SNAPSHOT_READER, "read_station_answer", lambda *a: None)
    monkeypatch.setattr(
        follow._SNAPSHOT_READER, "without_departed_run_duties", lambda payload: payload
    )
    directory = harness_sessions.sessions_dir()
    directory.mkdir(parents=True)
    clocks = {}
    panes = {}

    def tick(session, seconds, items):
        clocks[session] = seconds
        if session not in panes:
            (directory / f"{session}.json").write_text(
                json.dumps({"sessionId": session, "pid": os.getpid()})
            )
            panes[session] = follow._ObligationNudges(
                PROJECT, session, clock=lambda: clocks[session]
            )
        obligations.schedule_obligation_nudge(
            {"project": PROJECT, "session": session, "obligations": items},
            now=ORIGIN + timedelta(seconds=seconds),
        )
        return panes[session].poll()

    return tick


def test_a_freshly_rebuilt_duty_keeps_one_digest_and_one_row_for_an_hour(pane):
    rows = []
    digests = set()
    for seconds in range(0, 3601, 60):
        rows.extend(pane("rebuilt-session", seconds, [sweep_duty(seconds)]))
        digests.add(
            obligations.read_nudge_state(PROJECT, "rebuilt-session")["set_digest"]
        )
    assert len(digests) == 1, digests
    assert len(rows) == 1, [row["observed_at"] for row in rows]
    assert rows[0]["counts"] == {"sweep-failed": 1}


def test_a_duty_that_clears_and_returns_keeps_one_row_for_an_hour(pane):
    rows = []
    for seconds in range(0, 3601, 300):
        items = [sweep_duty(seconds)] if seconds % 600 == 0 else []
        rows.extend(pane("flapping-session", seconds, items))
    assert len(rows) == 1, [row["observed_at"] for row in rows]
    state = obligations.read_nudge_state(PROJECT, "flapping-session")
    assert state["backoff_step"] == 0
    assert not state.get("action_pending")


@pytest.mark.parametrize("change", ["run", "cause", "additional"])
def test_a_different_run_or_cause_draws_a_row_at_once(pane, change):
    original = sweep_duty(0)
    first = pane("changed-session", 0, [original])[0]
    assert pane("changed-session", 300, []) == []
    if change == "cause":
        items = [sweep_duty(600, kind="landing-refused")]
    else:
        replacement = sweep_duty(600, run="different-run")
        items = [original, replacement] if change == "additional" else [replacement]
    rows = pane("changed-session", 600, items)
    assert len(rows) == 1
    assert rows[0]["set_digest"] != first["set_digest"]


def test_a_digest_is_a_set_not_an_item_order_or_duplicate_count(pane):
    first = sweep_duty(0)
    second = sweep_duty(0, run="another-run")
    assert len(pane("set-session", 0, [first, second])) == 1
    digest = obligations.read_nudge_state(PROJECT, "set-session")["set_digest"]
    assert pane("set-session", 300, [second, first, first]) == []
    assert obligations.read_nudge_state(PROJECT, "set-session")["set_digest"] == digest
