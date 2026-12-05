"""Usage-paused coordinators keep their work and receive only current duties on return."""

import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from reckon import _store
from reckon import crew_follow_commands as follow
from reckon.crew import (
    directory,
    harness_sessions,
    lead_decisions,
    lost_session_work,
    lost_sessions,
    obligations,
    runs,
    station_obligations,
)

PROJECT = "pause-fixture"
SESSION = "paused-coordinator"
ORIGIN = datetime(2026, 1, 1, tzinfo=UTC)


def duty(run="owed-run"):
    return {
        "kind": "landing-refused",
        "run_id": run,
        "age_seconds": 900,
        "reason": "suite refused",
        "next_command": f"repair {run}",
    }


@pytest.fixture
def world(tmp_path, monkeypatch, isolated_reckon_home):
    home = harness_sessions.sessions_dir()
    home.mkdir(parents=True, exist_ok=True)
    (home / "owner.json").write_text(
        json.dumps({"sessionId": SESSION, "pid": os.getpid(), "cwd": str(tmp_path)})
    )
    root = tmp_path / "transcripts"
    leaf = root / "harness-project-directory"
    leaf.mkdir(parents=True)
    transcript = leaf / f"{SESSION}.jsonl"
    transcript.touch()
    monkeypatch.setattr(directory, "_TRANSCRIPT_ROOT", root)
    monkeypatch.setattr(
        lead_decisions, "mounted_project_docs", lambda: {PROJECT: tmp_path}
    )
    clock = [0]
    trace = []
    notices = follow._ObligationNudges(PROJECT, SESSION, clock=lambda: clock[0])

    def append(event):
        with transcript.open("a") as stream:
            stream.write(json.dumps(event) + "\n")

    def pause():
        append({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}})

    def resume():
        append({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}})

    def tick(seconds, items=None):
        clock[0] = seconds
        obligations.schedule_obligation_nudge(
            {
                "project": PROJECT,
                "session": SESSION,
                "obligations": [duty()] if items is None else items,
            },
            now=ORIGIN + timedelta(seconds=seconds),
        )
        drawn = notices.poll()
        trace.append({"seconds": seconds, "rows": len(drawn)})
        return drawn

    return SimpleNamespace(
        tick=tick,
        pause=pause,
        resume=resume,
        append=append,
        root=tmp_path,
        pane=follow.follower_row_path(session=SESSION),
        clock=clock,
        trace=trace,
        transcript=transcript,
    )


def test_an_hour_paused_draws_no_nudge_and_records_no_unanswered_duty(world):
    world.pause()
    rows = []
    for seconds in range(0, 3601, 60):
        rows.extend(world.tick(seconds, [duty(f"owed-{seconds}")]))
    state = obligations.read_nudge_state(PROJECT, SESSION)
    print("PAUSED_HOUR=" + json.dumps(world.trace))
    assert rows == [], rows
    assert state["classification"] == "paused"
    assert not state.get("stalled")
    assert not state.get("ledger")
    assert lost_session_work.stalled_work(PROJECT) == []
    assert lead_decisions.read_decisions(project=PROJECT)["total_count"] == 0
    store = SimpleNamespace(
        obligation_rows=list, station_value=lambda key: ORIGIN.isoformat()
    )
    snapshot = station_obligations.export_snapshot(
        store,
        project=PROJECT,
        home=world.root,
        now=ORIGIN + timedelta(hours=1),
        force=True,
    )
    assert json.loads(snapshot.read_text())["unanswered_obligations"] == []


@pytest.mark.parametrize("changed", [False, True])
def test_return_draws_one_current_digest_even_when_the_set_did_not_change(
    world, changed
):
    first = world.tick(0)
    assert len(first) == 1
    world.pause()
    assert world.tick(1) == []
    current = [duty("current-run")] if changed else [duty()]
    for seconds in range(60, 3601, 60):
        assert world.tick(seconds, current) == []
    world.resume()
    rows = world.tick(3602, current)
    assert len(rows) == 1, rows
    assert rows[0]["counts"] == {"landing-refused": 1}
    assert [item["run_id"] for item in rows[0]["urgent"]] == [current[0]["run_id"]]
    assert world.pane.feed(rows[0], now=3602) == rows
    assert world.tick(3603, current) == []
    assert world.tick(4203, current) == []
    print("RETURN_DIGEST=" + json.dumps(world.trace))


def test_a_row_queued_before_the_pause_is_refused_at_claim_and_at_the_pane(world):
    obligations.schedule_obligation_nudge(
        {"project": PROJECT, "session": SESSION, "obligations": [duty()]},
        now=ORIGIN,
    )
    row = obligations.read_nudge_state(PROJECT, SESSION)["nudge"]
    assert row
    world.pause()
    assert (
        obligations.claim_obligation_nudge(PROJECT, SESSION, row["nudge_id"]) is False
    )
    assert world.pane.feed(row, now=1) == []
    assert world.pane.feed({**row, "event": "plan-review-unanswered"}, now=1) == []
    world.tick(1)
    world.resume()
    current = world.tick(2, [duty("current-run")])
    assert len(current) == 1
    assert world.pane.feed(row, now=2) == []


def test_work_completed_during_the_pause_does_not_return_as_a_stale_digest(world):
    world.pause()
    assert world.tick(0) == []
    assert world.tick(3600, []) == []
    world.resume()
    assert world.tick(3601, []) == []
    assert obligations.read_nudge_state(PROJECT, SESSION)["classification"] == "active"


def test_return_has_one_digest_when_the_pre_pause_hourly_allowance_was_spent(world):
    for seconds in (0, 60, 120):
        assert len(world.tick(seconds, [duty(f"owed-{seconds}")])) == 1
    assert world.tick(180, [duty("still-owed")]) == []
    world.pause()
    assert world.tick(181, [duty("still-owed")]) == []
    paused = obligations.read_nudge_state(PROJECT, SESSION)
    assert paused["classification"] == "paused"
    assert not paused["stalled"]
    world.resume()
    rows = world.tick(182, [duty("current-run")])
    assert len(rows) == 1
    assert rows[0]["classification"] == "active"
    assert world.tick(183, [duty("current-run")]) == []


@pytest.mark.parametrize(
    "event",
    [
        {"type": "user", "message": {"content": "rate_limit_event rejected"}},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "text",
                        "text": "The usage limit is reached in this example.",
                    }
                ]
            },
        },
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed_warning",
                "overageStatus": "rejected",
            },
        },
    ],
)
def test_prose_and_an_account_warning_are_not_a_session_pause(world, event):
    world.append(event)
    assert len(world.tick(0)) == 1


def test_a_served_assistant_turn_ends_the_pause_but_a_user_prompt_does_not(world):
    world.append(
        {
            "type": "assistant",
            "isApiErrorMessage": True,
            "error": "rate_limit",
            "message": {"content": []},
        }
    )
    world.append({"type": "user", "message": {"content": "continue"}})
    assert world.tick(0) == []
    world.append(
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "Continuing."}]},
        }
    )
    assert len(world.tick(3600)) == 1


def test_a_newer_served_transcript_returns_the_session_and_draws_one_digest(
    world, monkeypatch
):
    direct = world.root / "transcripts" / str(world.root).replace("/", "-")
    direct.mkdir()
    direct_transcript = direct / f"{SESSION}.jsonl"
    direct_transcript.write_text(
        json.dumps(
            {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}
        )
        + "\n"
    )
    os.utime(direct_transcript, ns=(1000, 1000))
    world.pause()
    os.utime(world.transcript, ns=(2000, 2000))
    assert world.tick(0) == []
    assert obligations.session_usage_paused(SESSION) is True

    world.resume()
    os.utime(world.transcript, ns=(3000, 3000))
    assert directory._session_transcripts([SESSION])[SESSION] == world.transcript
    assert obligations.session_usage_paused(SESSION) is False
    rows = world.tick(3600, [duty("current-run")])
    assert len(rows) == 1
    assert rows[0]["classification"] == "active"
    assert [item["run_id"] for item in rows[0]["urgent"]] == ["current-run"]
    assert world.pane.feed(rows[0], now=3600) == rows
    assert world.tick(3601, [duty("current-run")]) == []

    monkeypatch.setattr(lost_sessions, "_unattended_seconds", lambda *a, **k: 3600)
    assert (
        lost_sessions.session_lost(
            PROJECT,
            SESSION,
            now=ORIGIN + timedelta(hours=1),
            after_hours=0,
            harness_ended=True,
            live_sessions=set(),
            census_pairs=set(),
        )["lost"]
        is True
    )


def test_a_pause_is_neither_a_lost_session_nor_a_set_aside_refusal(world, monkeypatch):
    pointer = {
        "run_id": "refused-worker",
        "session": SESSION,
        "project": PROJECT,
        "created_at": ORIGIN.isoformat(),
        "node": {"plan": "work"},
    }
    monkeypatch.setattr(lost_sessions, "_unattended_seconds", lambda *a, **k: 3600)
    monkeypatch.setattr(obligations, "_plan_coordinator_sessions", lambda *a, **k: {})
    monkeypatch.setattr(
        obligations.recovery_classification,
        "refused_landing_remedy",
        lambda p: {"set_aside": True},
    )
    options = {
        "pointers": [pointer],
        "now": ORIGIN + timedelta(hours=1),
        "after_hours": 0,
        "harness_ended": True,
        "live_sessions": set(),
        "census_pairs": set(),
    }
    assert lost_sessions.session_lost(PROJECT, SESSION, **options)["lost"] is True
    assert obligations.duty_charge_session(pointer, pointer) is None
    world.pause()
    assert lost_sessions.session_lost(PROJECT, SESSION, **options)["lost"] is False
    assert obligations.duty_charge_session(pointer, pointer) == SESSION
    assert obligations.set_aside_obligations(PROJECT, pointers=[pointer]) == []
    world.resume()
    assert lost_sessions.session_lost(PROJECT, SESSION, **options)["lost"] is True


def test_worker_observation_advances_identically_while_its_coordinator_is_paused(
    world, monkeypatch
):
    from reckon.crew.dispatch_sessions import observe

    config = {"backends": {"worker": {"launch": "cli", "command": "codex"}}}
    streams = {}
    for owner in (SESSION, "attended-coordinator"):
        stream = world.root / f"{owner}.jsonl"
        stream.write_text(
            json.dumps({"type": "thread.started", "thread_id": f"worker-{owner}"})
            + "\n"
        )
        streams[owner] = stream
        _store.write_json_atomically(
            runs.pointer_path(owner),
            {
                "run_id": owner,
                "project": PROJECT,
                "session": owner,
                "backend": "worker",
                "launch": "cli",
                "argv": ["codex"],
                "log_path": str(stream),
                "manifest_path": str(world.root / f"{owner}.md"),
                "phase": "starting",
                "pid": os.getpid(),
                "node": {"id": "worker", "plan": "work"},
            },
        )
    world.pause()
    phases = []
    for seconds in (0, 1800, 3600):
        world.tick(seconds)
        if seconds == 3600:
            for stream in streams.values():
                with stream.open("a") as output:
                    output.write(
                        json.dumps(
                            {
                                "type": "turn.completed",
                                "usage": {"input_tokens": 10, "output_tokens": 2},
                            }
                        )
                        + "\n"
                    )
        readings = [observe(owner, config=config) for owner in streams]
        assert readings[0]["phase"] == readings[1]["phase"]
        assert readings[0]["session"] == SESSION
        assert not readings[0].get("discarded")
        phases.append(readings[0]["phase"])
    assert phases[-1] != phases[0], phases
    assert lost_session_work.stalled_work(PROJECT) == []
