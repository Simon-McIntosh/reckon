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


@pytest.fixture(params=["direct", "published"])
def duty_payload(request, monkeypatch, world):
    if request.param == "direct":
        return lambda session: obligations.obligations(PROJECT, session)

    from reckon.crew import obligation_snapshot

    def refuse_direct_view(*args, **kwargs):
        raise AssertionError("a published duty must use its fleet state as its source")

    monkeypatch.setattr(obligations, "_obligations_view", refuse_direct_view)

    def published(session):
        state = obligation_snapshot.fleet_state(
            PROJECT, now=ORIGIN + timedelta(seconds=1800)
        )
        return obligation_snapshot.payload_for(state, session)

    return published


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


@pytest.mark.parametrize("action", ["adopt", "retire"])
def test_a_stalled_set_without_a_live_pointer_still_reaches_the_lead(
    world, monkeypatch, action, duty_payload
):
    from reckon.crew import lost_sessions, promotion_requests

    own = {
        "kind": "landing-refused",
        "run_id": "promoted-run",
        "plan": "work",
        "age_seconds": 0,
    }
    ignored = {"kind": "run-queued", "run_id": "waiting-run", "age_seconds": 9999}
    world.tick("unreachable", 0, items=[own, ignored])
    world.tick("unreachable", 1800, items=[own, ignored])
    record = lost_session_work.open_decisions()[0]
    assert record["records"][0]["run_id"] == "promoted-run"
    assert [item["run_id"] for item in record["obligations"]] == ["promoted-run"]
    monkeypatch.setattr(
        lost_sessions, "live_process_sessions", lambda sessions: {"active"}
    )
    current = [own, {**own, "kind": "promotion-failed"}]
    monkeypatch.setattr(
        promotion_requests,
        "failure_obligations",
        lambda project, session, **kwargs: (
            list(current) if session == "unreachable" else []
        ),
    )
    before = duty_payload("unreachable")["obligations"]
    assert [
        item["kind"] for item in before if item.get("run_id") == "promoted-run"
    ] == ["landing-refused"]
    answer = {"action": action}
    if action == "adopt":
        answer["session"] = "active"
    result = lost_session_work.answer_decision(
        record["id"], {"promoted-run": answer}, answered_by="lead"
    )
    assert result["adopted" if action == "adopt" else "retired"] == ["promoted-run"]
    assert lost_session_work.open_decisions() == []
    stored = lost_session_work._read(lost_session_work.decision_path("unreachable"))
    assert stored["answers"] == {"promoted-run": answer}
    assert not runs.pointer_path("promoted-run").exists()

    def owed(session):
        return [
            item
            for item in duty_payload(session)["obligations"]
            if item.get("run_id") == "promoted-run"
            and item.get("kind") in {"landing-refused", "promotion-failed"}
        ]

    assert owed("unreachable") == []
    assert bool(owed("active")) is (action == "adopt")
    current.clear()
    assert owed("active") == [], "resolved source duties must not be replayed"
    current.append({**own, "reason": "a different refusal"})
    assert owed("unreachable"), "an answer must not dispose of a later refusal"
    assert owed("active") == []
    later = {**own, "run_id": "later-run"}
    current[:] = [own, later]
    world.tick("unreachable", 10000, items=[later])
    assert lost_session_work.open_decisions(), "the next owed set needs its own answer"
    assert owed("unreachable") == []
    assert bool(owed("active")) is (action == "adopt")
    lost_session_work.answer_decision(record["id"], {"later-run": {"action": "retire"}})
    assert owed("unreachable") == []
    assert bool(owed("active")) is (action == "adopt")
    refreshed = lost_session_work.raise_lost_session_work(
        [runs.read_pointer("run-unreachable")],
        answers=[{"session": "unreachable", "lost": True}],
        moment=ORIGIN + timedelta(seconds=20000),
    )
    assert refreshed["written"] == [record["id"]] and refreshed["errors"] == []
    assert owed("unreachable") == []
    assert bool(owed("active")) is (action == "adopt")


def test_pointerless_answers_refuse_dead_adopters_and_uncaptured_runs(
    world, monkeypatch
):
    from reckon.crew import lost_sessions

    own = {"kind": "landing-refused", "run_id": "promoted-run", "age_seconds": 0}
    world.tick("unreachable", 0, items=[own])
    world.tick("unreachable", 1800, items=[own])
    path = lost_session_work.decision_path("unreachable")
    before = path.read_bytes()
    pointer = runs.pointer_path("run-unreachable").read_bytes()
    monkeypatch.setattr(lost_sessions, "live_process_sessions", lambda sessions: set())
    with pytest.raises(ValueError, match="no live process") as refusal:
        lost_session_work.answer_decision(
            lost_session_work.decision_id("unreachable"),
            {"promoted-run": {"action": "adopt", "session": "gone"}},
        )
    print(f"REFUSED: {refusal.value}")
    monkeypatch.setattr(
        lost_sessions, "live_process_sessions", lambda sessions: {"active"}
    )
    with pytest.raises(ValueError, match="no live run 'uncaptured-run'") as refusal:
        lost_session_work.answer_decision(
            lost_session_work.decision_id("unreachable"),
            {
                "uncaptured-run": {"action": "adopt", "session": "active"},
                "run-unreachable": {"action": "retire"},
            },
        )
    print(f"REFUSED: {refusal.value}")
    assert path.read_bytes() == before
    assert runs.pointer_path("run-unreachable").read_bytes() == pointer


@pytest.mark.parametrize("action", ["adopt", "retire"])
def test_pointerless_work_keeps_its_owner_through_a_second_handoff(
    world, monkeypatch, action, duty_payload
):
    from reckon.crew import lost_sessions, promotion_requests

    own = {"kind": "landing-refused", "run_id": "promoted-run", "age_seconds": 0}
    monkeypatch.setattr(
        promotion_requests,
        "failure_obligations",
        lambda project, session, **kwargs: [own] if session == "unreachable" else [],
    )
    monkeypatch.setattr(
        lost_sessions, "live_process_sessions", lambda sessions: {"active", "third"}
    )
    world.tick("unreachable", 0, items=[own])
    world.tick("unreachable", 1800, items=[own])
    lost_session_work.answer_decision(
        lost_session_work.decision_id("unreachable"),
        {"promoted-run": {"action": "adopt", "session": "active"}},
    )

    def owed(session):
        return [
            item
            for item in duty_payload(session)["obligations"]
            if item.get("run_id") == "promoted-run"
            and item.get("kind") == "landing-refused"
        ]

    assert owed("active"), "the first adopter must carry the live source duty"
    world.reachable["active"] = False
    world.tick("active", 0, items=[own])
    world.tick("active", 1800, items=[own])
    answer = {"action": action}
    if action == "adopt":
        answer["session"] = "third"
    lost_session_work.answer_decision(
        lost_session_work.decision_id("active"), {"promoted-run": answer}
    )
    assert owed("unreachable") == []
    assert owed("active") == []
    assert bool(owed("third")) is (action == "adopt")


def test_an_existing_lost_session_decision_keeps_its_work_when_nudging_escalates(world):
    lead_decisions.record_decision_at(
        {
            "project": PROJECT,
            "session": "unreachable",
            "plan": "work",
            "section": "delivery",
            "question": "Adopt or retire the work?",
            "context": "The session is lost.",
            "options": lost_session_work.OPTIONS,
            "recommended": "adopt",
            "lost_session": "unreachable",
            "records": [
                {
                    "run_id": "earlier-run",
                    "project": PROJECT,
                    "plan": "work",
                    "section": "delivery",
                }
            ],
        },
        decision_id=lost_session_work.decision_id("unreachable"),
    )
    world.tick("unreachable", 0)
    world.tick("unreachable", 1800)
    decisions = lost_session_work.open_decisions()
    assert len(decisions) == 1
    assert {row["run_id"] for row in decisions[0]["records"]} == {
        "earlier-run",
        "run-unreachable",
    }
    assert decisions[0]["obligations"][0]["run_id"] == "run-unreachable"


@pytest.mark.parametrize("producer", ["snapshot", "station"])
def test_an_unreachable_schedule_keeps_ticking_without_registered_followers(
    world, monkeypatch, producer
):
    from reckon.crew import obligation_snapshot, station_obligations

    world.tick("unreachable", 0)
    state = SimpleNamespace(findings=[], pointers={})
    monkeypatch.setattr(obligation_snapshot, "fleet_state", lambda *a, **k: state)
    monkeypatch.setattr(
        obligation_snapshot,
        "payload_for",
        lambda state, session: {
            "project": PROJECT,
            "session": session,
            "summary": {},
            "obligations": [
                {
                    "kind": "landing-refused",
                    "run_id": "run-unreachable",
                    "plan": "work",
                    "section": "delivery",
                    "age_seconds": 1800,
                    "reason": "suite refused",
                    "next_command": "repair the run",
                }
            ],
        },
    )
    if producer == "snapshot":
        obligation_snapshot.sweep(
            PROJECT,
            sessions=[],
            producer={},
            stream_offset=0,
            transition_fired=True,
            now=ORIGIN + timedelta(seconds=1800),
        )
    else:
        monkeypatch.setattr(station_obligations, "follower_rows", lambda project: [])
        monkeypatch.setattr(
            station_obligations, "live_host_sessions", lambda project: set()
        )
        monkeypatch.setattr(station_obligations, "_station_producer", lambda store: {})
        monkeypatch.setattr(station_obligations, "_drop_absent", lambda *a: [])
        store = SimpleNamespace(
            root=str(world.root), read_obligation=lambda session: None
        )
        station_obligations.refresh(
            store, project=PROJECT, inputs={}, now=ORIGIN + timedelta(seconds=1800)
        )
    decisions = lost_session_work.open_decisions()
    assert len(decisions) == 1, "losing the follower must not lose the escalation clock"
    assert decisions[0]["lost_session"] == "unreachable"


def test_adoption_into_a_session_without_a_live_process_is_refused(world, monkeypatch):
    from reckon.crew import lost_sessions

    world.tick("unreachable", 0)
    world.tick("unreachable", 1800)
    monkeypatch.setattr(lost_sessions, "live_process_sessions", lambda sessions: set())
    with pytest.raises(ValueError, match="live"):
        lost_session_work.answer_decision(
            lost_session_work.decision_id("unreachable"),
            {
                "run-unreachable": {"action": "adopt", "session": "gone"},
            },
        )
    assert runs.read_pointer("run-unreachable")["session"] == "unreachable"
    assert lost_session_work.open_decisions()[0]["choice"] == ""


def test_a_command_before_the_first_nudge_does_not_answer_that_nudge(world):
    obligations.note_nudge_action(PROJECT, "silent", now=ORIGIN - timedelta(seconds=1))
    for seconds in (0, 600, 1800, 4200, 4201):
        world.tick("silent", seconds)
    assert len(world.emitted["silent"]) == 3
    assert len(lost_session_work.open_decisions()) == 1
    assert obligations.read_nudge_state(PROJECT, "silent")["nudge"] is None


@pytest.mark.parametrize("delivered", [True, False])
def test_an_unobserved_session_can_confirm_its_first_delivery(world, delivered):
    world.reachable["silent"] = None
    for seconds in (0, 1, 600, 1800, 1801, 4200):
        world.tick("silent", seconds, deliver=delivered)
    state = obligations.read_nudge_state(PROJECT, "silent")
    assert len(world.emitted["silent"]) == (3 if delivered else 0)
    assert state["classification"] == ("silent" if delivered else "unreachable")
    assert state["stalled"] is True
    assert len(lost_session_work.open_decisions()) == 1


def test_a_released_follower_does_not_get_an_unobserved_first_delivery(
    world, monkeypatch
):
    world.reachable["silent"] = None
    monkeypatch.setattr(
        runs,
        "follower_state",
        lambda *a: {
            "live": False,
            "registered": False,
            "released": True,
        },
    )
    world.tick("silent", 0)
    world.tick("silent", 1800)
    assert world.emitted["silent"] == []
    assert len(lost_session_work.open_decisions()) == 1
