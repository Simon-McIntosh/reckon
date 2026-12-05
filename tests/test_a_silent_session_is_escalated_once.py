"""Confirmed nudges stop at a single lead decision when their owner stops acting."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from reckon import _store
from reckon.crew import directory, lead_decisions, lost_session_work, obligations, runs

PROJECT = "escalation-fixture"
ORIGIN = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def world(tmp_path, monkeypatch, isolated_reckon_home):
    monkeypatch.setattr(
        lead_decisions, "mounted_project_docs", lambda: {PROJECT: tmp_path}
    )
    reachable = {"active": True, "silent": True, "unreachable": False}
    monkeypatch.setattr(
        obligations,
        "_session_reachability",
        lambda sessions: {session: reachable.get(session) for session in sessions},
    )
    monkeypatch.setattr(runs, "follower_state", lambda *a: {"live": False})
    for session in reachable:
        _store.write_json_atomically(
            runs.pointer_path(f"run-{session}"),
            {
                "run_id": f"run-{session}",
                "session": session,
                "project": PROJECT,
                "repo": str(tmp_path),
                "phase": "blocked",
                "role": "implement",
                "node": {"plan": "work", "section": "delivery"},
                "created_at": ORIGIN.isoformat(),
            },
        )
    emitted = {session: [] for session in reachable}

    def tick(session, seconds, *, deliver=True, items=None):
        now = ORIGIN + timedelta(seconds=seconds)
        obligations.schedule_obligation_nudge(
            {
                "project": PROJECT,
                "session": session,
                "obligations": items
                if items is not None
                else [
                    {
                        "kind": "landing-refused",
                        "run_id": f"run-{session}",
                        "plan": "work",
                        "section": "delivery",
                        "age_seconds": seconds,
                        "reason": "suite refused",
                        "next_command": "repair the run",
                    }
                ],
            },
            now=now,
        )
        state = obligations.read_nudge_state(PROJECT, session)
        row = state.get("nudge")
        if (
            deliver
            and row
            and obligations.claim_obligation_nudge(PROJECT, session, row["nudge_id"])
        ):
            emitted[session].append(row)
        return obligations.read_nudge_state(PROJECT, session)

    return SimpleNamespace(
        tick=tick, emitted=emitted, reachable=reachable, root=tmp_path
    )


def test_three_sessions_escalate_only_the_unanswered_owners(world):
    for at in (0, 600, 1800, 1801, 4200, 9000, 20000):
        if at:
            obligations.note_nudge_action(
                PROJECT, "active", now=ORIGIN + timedelta(seconds=at - 1)
            )
        for session in ("active", "silent", "unreachable"):
            world.tick(session, at)
    decisions = {
        record["lost_session"]: record for record in lost_session_work.open_decisions()
    }
    assert set(decisions) == {"silent", "unreachable"}, decisions
    assert len(world.emitted["silent"]) == 3
    assert world.emitted["unreachable"] == []
    assert len(world.emitted["active"]) > 3
    for session, record in decisions.items():
        assert record["id"] == lost_session_work.decision_id(session)
        assert {option["value"] for option in record["options"]} == {"adopt", "retire"}
        assert record["obligations"][0]["run_id"] == f"run-{session}"
        assert record["records"][0]["run_id"] == f"run-{session}"
        state = obligations.read_nudge_state(PROJECT, session)
        assert state["stalled"] is True
        assert state["nudge"] is None
        ledger = state["ledger"]
        assert sum(row["event"] == "obligation-escalation" for row in ledger) == 1
        assert sum(row["event"] == "obligation-nudge" for row in ledger) == len(
            world.emitted[session]
        )
        assert all(
            row["set_digest"]
            and row["classification"] in {"active", "silent", "unreachable"}
            and isinstance(row["backoff_step"], int)
            for row in ledger
        )
    print(
        "silent: 3 nudges, 1 decision; unreachable: 0 nudges, 1 decision; active: 0 decisions"
    )


def test_unreachable_timeout_has_an_exact_boundary_and_reuses_the_decision(world):
    world.tick("unreachable", 0)
    world.tick("unreachable", 1799)
    assert lost_session_work.open_decisions() == []
    world.tick("unreachable", 1800)
    path = lost_session_work.decision_path("unreachable")
    assert path.is_file(), "thirty minutes unreachable must raise the lead decision"
    before = path.read_bytes()
    stamp = path.stat().st_mtime_ns
    world.tick("unreachable", 10000)
    assert path.read_bytes() == before and path.stat().st_mtime_ns == stamp


def test_a_missing_delivery_receipt_is_unreachable_even_with_a_live_harness(world):
    world.tick("silent", 0, deliver=False)
    world.tick("silent", 1, deliver=False)
    world.tick("silent", 1800, deliver=False)
    assert lost_session_work.open_decisions() == []
    state = world.tick("silent", 1801, deliver=False)
    assert state.get("classification") == "unreachable", state
    assert state.get("stalled") is True
    assert len(lost_session_work.open_decisions()) == 1
    assert world.emitted["silent"] == []


def test_an_action_or_shrinking_set_resets_the_unanswered_count(world):
    extra = {"kind": "landing-refused", "run_id": "other", "age_seconds": 0}
    own = {"kind": "landing-refused", "run_id": "run-silent", "age_seconds": 0}
    world.tick("silent", 0, items=[own, extra])
    world.tick("silent", 600, items=[own, extra])
    state = world.tick("silent", 1200, items=[own])
    assert state.get("classification") == "active", state
    assert state.get("unanswered_nudges") == 1
    assert state["backoff_step"] == 0
    assert lost_session_work.open_decisions() == []


def test_changed_set_does_not_inherit_three_unanswered_nudges(world):
    for at in (0, 600, 1800):
        world.tick("silent", at)
    state = world.tick(
        "silent",
        1801,
        items=[
            {
                "kind": "landing-refused",
                "run_id": "changed",
                "age_seconds": 0,
            }
        ],
    )
    assert state.get("stalled") is not True
    assert lost_session_work.open_decisions() == []


def test_directory_and_fleet_name_the_stalled_session(world, monkeypatch):
    from reckon import fleet_index

    world.tick("unreachable", 0)
    world.tick("unreachable", 1800)
    monkeypatch.setattr(directory, "_session_transcripts", lambda sessions: {})
    view = directory.directory(PROJECT)
    row = next(row for row in view["coordinators"] if row["session"] == "unreachable")
    assert row["state"] == "stalled", row
    assert row["obligation_nudge"]["classification"] == "unreachable"
    monkeypatch.setattr("reckon.serve.discover_plans", lambda *a: {"inventory": []})
    row = fleet_index.compute_project_row(world.root / "docs", PROJECT)
    assert "unreachable" in row["stalled_sessions"]


def test_a_crew_command_carrying_the_session_records_activity(world, monkeypatch):
    from reckon.cli import main

    world.tick("active", 0)
    monkeypatch.setattr(
        obligations, "_utc_now", lambda: ORIGIN + timedelta(seconds=100)
    )
    result = CliRunner().invoke(
        main,
        ["crew", "view", "obligations", "--project", PROJECT, "--session", "active"],
    )
    assert result.exit_code == 0, result.output
    state = world.tick("active", 600)
    assert state.get("classification") == "active", state
    assert state["backoff_step"] == 0


def test_an_escalated_decision_uses_the_existing_adopt_and_retire_answers(
    world, monkeypatch
):
    from reckon.crew import lost_sessions

    for session in ("silent", "unreachable"):
        world.reachable[session] = False
        world.tick(session, 0)
        world.tick(session, 1800)
    monkeypatch.setattr(
        lost_sessions, "live_process_sessions", lambda sessions: {"active"}
    )
    adopted = lost_session_work.answer_decision(
        lost_session_work.decision_id("silent"),
        {
            "run-silent": {"action": "adopt", "session": "active"},
        },
    )
    assert adopted["adopted"] == ["run-silent"]
    assert runs.read_pointer("run-silent")["session"] == "active"
    retired = lost_session_work.answer_decision(
        lost_session_work.decision_id("unreachable"),
        {
            "run-unreachable": {"action": "retire"},
        },
    )
    assert retired["retired"] == ["run-unreachable"]
    assert not runs.pointer_path("run-unreachable").exists()
