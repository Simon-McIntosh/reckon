"""Unanswered nudges stop, and unreachable duties are adopted or parked."""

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
    coordinators = {}
    from reckon.crew import plan_coordinator

    monkeypatch.setattr(
        plan_coordinator,
        "resolve_plan_coordinators",
        lambda project, **kwargs: {
            "plans": {
                plan: {"coordinator": session, "live": reachable.get(session) is True}
                for plan, session in coordinators.items()
            }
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
        tick=tick,
        emitted=emitted,
        reachable=reachable,
        root=tmp_path,
        coordinators=coordinators,
    )


def legacy_decision(world, items):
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
            "set_digest": "captured-duty",
            "obligations": items,
            "records": [
                {
                    "run_id": item["run_id"],
                    "project": PROJECT,
                    "plan": "work",
                    "section": "delivery",
                }
                for item in items
            ],
        },
        decision_id=lost_session_work.decision_id("unreachable"),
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
    import json

    from reckon.crew import station_obligations

    for at in (0, 600, 1800, 1801, 4200, 9000, 20000):
        if at:
            obligations.note_nudge_action(
                PROJECT, "active", now=ORIGIN + timedelta(seconds=at - 1)
            )
        for session in ("active", "silent", "unreachable"):
            world.tick(session, at)
    records = {
        record["session"]: record for record in lost_session_work.stalled_work(PROJECT)
    }
    assert set(records) == {"silent", "unreachable"}
    assert lost_session_work.open_decisions() == []
    assert len(world.emitted["silent"]) == 3
    assert world.emitted["unreachable"] == []
    assert len(world.emitted["active"]) > 3
    for session, record in records.items():
        assert record["obligations"][0]["run_id"] == f"run-{session}"
        state = obligations.read_nudge_state(PROJECT, session)
        assert state["stalled"] is True and state["nudge"] is None
        assert state["station_record_id"] == record["id"]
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
    store = SimpleNamespace(
        obligation_rows=list, station_value=lambda key: ORIGIN.isoformat()
    )
    path = station_obligations.export_snapshot(
        store, project=PROJECT, home=world.root, now=ORIGIN, force=True
    )
    snapshot = json.loads(path.read_text())
    assert {row["id"] for row in snapshot["unanswered_obligations"]} == {
        row["id"] for row in records.values()
    }
    print(
        "silent: 3 nudges, 1 station record; unreachable: 0 nudges, 1 parked set; lead decisions: 0"
    )


def test_unreachable_timeout_has_an_exact_boundary_and_reuses_the_station_record(world):
    world.tick("unreachable", 0)
    world.tick("unreachable", 1799)
    assert lost_session_work.stalled_work(PROJECT) == []
    state = world.tick("unreachable", 1800)
    path = lost_session_work._stalled_work_dir() / (
        state["station_record_id"] + ".json"
    )
    assert path.is_file(), "thirty minutes unreachable must record the unanswered set"
    before, stamp = path.read_bytes(), path.stat().st_mtime_ns
    world.tick("unreachable", 10000)
    assert path.read_bytes() == before and path.stat().st_mtime_ns == stamp
    assert lost_session_work.open_decisions() == []


def test_a_silent_station_record_routes_when_its_owner_becomes_unreachable(world):
    for seconds in (0, 600, 1800, 1801):
        world.tick("silent", seconds)
    record = lost_session_work.stalled_work(PROJECT)[0]
    world.reachable["silent"] = False
    world.coordinators["work"] = "active"
    world.tick("silent", 2000)
    world.tick("silent", 3799)
    assert runs.read_pointer("run-silent")["session"] == "silent"
    state = world.tick("silent", 3800)
    assert runs.read_pointer("run-silent")["session"] == "active"
    assert [row["id"] for row in lost_session_work.stalled_work(PROJECT)] == [
        record["id"]
    ]
    assert sum(row["event"] == "obligation-escalation" for row in state["ledger"]) == 1
    assert len(world.emitted["silent"]) == 3
    assert lost_session_work.open_decisions() == []


def test_a_missing_delivery_receipt_is_unreachable_even_with_a_live_harness(world):
    world.tick("silent", 0, deliver=False)
    world.tick("silent", 1, deliver=False)
    world.tick("silent", 1800, deliver=False)
    assert lost_session_work.open_decisions() == []
    state = world.tick("silent", 1801, deliver=False)
    assert state.get("classification") == "unreachable", state
    assert state.get("stalled") is True
    assert lost_session_work.open_decisions() == []
    assert len(lost_session_work.stalled_work(PROJECT)) == 1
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


def test_unreachable_work_uses_the_live_coordinator_or_queue(world, monkeypatch):
    from reckon.crew.queue_view import queue_view

    world.coordinators["work"] = "active"
    world.tick("unreachable", 0)
    world.tick("unreachable", 1800)
    assert runs.read_pointer("run-unreachable")["session"] == "active"
    assert (
        lost_session_work.stalled_work(PROJECT)[0]["routes"][0]["status"] == "adopted"
    )
    world.coordinators.clear()
    world.reachable["silent"] = False
    from reckon.crew import promotion_requests

    parked = {
        "kind": "landing-refused",
        "run_id": "parked-run",
        "plan": "work",
        "reason": "suite refused",
        "age_seconds": 0,
    }
    monkeypatch.setattr(
        promotion_requests,
        "failure_obligations",
        lambda project, session, **kwargs: [parked] if session == "silent" else [],
    )
    world.tick("silent", 0, items=[parked])
    world.tick("silent", 1800, items=[parked])
    view = queue_view(
        PROJECT, checkout_path=str(world.root), now=ORIGIN + timedelta(seconds=1800)
    )
    assert [row["run_id"] for row in view["parked_obligations"]] == ["parked-run"]
    assert "no live coordinator" in view["parked_obligations"][0]["reason"]
    assert lost_session_work.open_decisions() == []
    pointer = {
        "run_id": "parked-run",
        "project": PROJECT,
        "session": "silent",
        "role": "implement",
        "phase": "queued",
    }
    active = runs.read_pointer("run-active")
    kept, skipped = lost_session_work.suppress_lost_session_requests(
        [pointer, active], sessions=set()
    )
    assert kept == [active] and skipped == ["parked-run"]
    refusal = lost_session_work.skip_lost_session_landings(pointer, sessions=set())
    assert "no live coordinator" in refusal
    print(f"REFUSED: {refusal}")


@pytest.mark.parametrize("route", ["adopt", "park"])
def test_a_stalled_set_without_a_live_pointer_is_adopted_or_parked(
    world, monkeypatch, route, duty_payload
):
    from reckon.crew import promotion_requests
    from reckon.crew.queue_view import queue_view

    own = {
        "kind": "landing-refused",
        "run_id": "promoted-run",
        "plan": "work",
        "age_seconds": 0,
    }
    ignored = {"kind": "run-queued", "run_id": "waiting-run", "age_seconds": 9999}
    current = [own, {**own, "kind": "promotion-failed"}]
    monkeypatch.setattr(
        promotion_requests,
        "failure_obligations",
        lambda project, session, **kwargs: (
            list(current) if session == "unreachable" else []
        ),
    )

    def owed(session):
        return [
            item
            for item in duty_payload(session)["obligations"]
            if item.get("run_id") == "promoted-run"
            and item.get("kind") in {"landing-refused", "promotion-failed"}
        ]

    assert [item["kind"] for item in owed("unreachable")] == ["landing-refused"]
    world.coordinators["work"] = "active" if route == "adopt" else "gone"
    world.tick("unreachable", 0, items=[own, ignored])
    world.tick("unreachable", 1800, items=[own, ignored])
    record = lost_session_work.stalled_work(PROJECT)[0]
    assert [item["run_id"] for item in record["obligations"]] == ["promoted-run"]
    assert record["routes"][0]["status"] == (
        "adopted" if route == "adopt" else "parked"
    )
    assert lost_session_work.open_decisions() == []
    assert not runs.pointer_path("promoted-run").exists()
    assert owed("unreachable") == []
    assert bool(owed("active")) is (route == "adopt")
    queue = queue_view(PROJECT, checkout_path=str(world.root), now=ORIGIN)
    assert bool(queue["parked_obligations"]) is (route == "park")
    if route == "park":
        assert "no live coordinator" in queue["parked_obligations"][0]["reason"]
    current.clear()
    assert owed("active") == [], "resolved source duties must not be replayed"
    assert (
        queue_view(PROJECT, checkout_path=str(world.root), now=ORIGIN)[
            "parked_obligations"
        ]
        == []
    )
    current.append({**own, "reason": "a different refusal"})
    assert owed("unreachable"), "routing must not dispose of a later refusal"
    assert owed("active") == []
    later = {**own, "run_id": "later-run"}
    current[:] = [own, later]
    world.tick("unreachable", 10000, items=[later])
    assert len(lost_session_work.stalled_work(PROJECT)) == 2
    assert owed("unreachable") == []
    assert bool(owed("active")) is (route == "adopt")


def test_pointerless_answers_refuse_dead_adopters_and_uncaptured_runs(
    world, monkeypatch
):
    from reckon.crew import lost_sessions

    own = {"kind": "landing-refused", "run_id": "promoted-run", "age_seconds": 0}
    legacy_decision(world, [own])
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


@pytest.mark.parametrize("route", ["adopt", "park"])
def test_pointerless_work_keeps_its_owner_through_a_second_handoff(
    world, monkeypatch, route, duty_payload
):
    from reckon.crew import promotion_requests
    from reckon.crew.queue_view import queue_view

    own = {
        "kind": "landing-refused",
        "run_id": "promoted-run",
        "plan": "work",
        "age_seconds": 0,
    }
    monkeypatch.setattr(
        promotion_requests,
        "failure_obligations",
        lambda project, session, **kwargs: [own] if session == "unreachable" else [],
    )
    world.coordinators["work"] = "active"
    world.tick("unreachable", 0, items=[own])
    world.tick("unreachable", 1800, items=[own])

    def owed(session):
        return [
            item
            for item in duty_payload(session)["obligations"]
            if item.get("run_id") == "promoted-run"
            and item.get("kind") == "landing-refused"
        ]

    assert owed("active"), "the first adopter must carry the live source duty"
    world.reachable["active"] = False
    world.reachable["third"] = True
    world.coordinators.clear()
    if route == "adopt":
        world.coordinators["work"] = "third"
    world.tick("active", 0, items=[own])
    world.tick("active", 1800, items=[own])
    assert owed("unreachable") == []
    assert owed("active") == []
    assert bool(owed("third")) is (route == "adopt")
    queue = queue_view(PROJECT, checkout_path=str(world.root), now=ORIGIN)
    assert bool(queue["parked_obligations"]) is (route == "park")
    assert lost_session_work.open_decisions() == []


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
    }
    assert "obligations" not in decisions[0]
    refresh = lost_session_work.raise_lost_session_work(
        [runs.read_pointer("run-unreachable")],
        answers=[{"session": "unreachable", "lost": True}],
        moment=ORIGIN + timedelta(seconds=20000),
    )
    assert refresh["written"] == [] and refresh["errors"] == []
    assert lost_session_work.open_decisions() == decisions
    assert (
        lost_session_work.stalled_work(PROJECT)[0]["obligations"][0]["run_id"]
        == "run-unreachable"
    )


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
    records = lost_session_work.stalled_work(PROJECT)
    assert len(records) == 1, "losing the follower must not lose the routing clock"
    assert records[0]["session"] == "unreachable"
    assert lost_session_work.open_decisions() == []


def test_adoption_into_a_session_without_a_live_process_is_refused(world, monkeypatch):
    from reckon.crew import lost_sessions

    legacy_decision(world, [{"kind": "landing-refused", "run_id": "run-unreachable"}])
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
    assert lost_session_work.open_decisions() == []
    assert len(lost_session_work.stalled_work(PROJECT)) == 1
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
    assert lost_session_work.open_decisions() == []
    assert len(lost_session_work.stalled_work(PROJECT)) == 1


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
    assert lost_session_work.open_decisions() == []
    assert len(lost_session_work.stalled_work(PROJECT)) == 1
