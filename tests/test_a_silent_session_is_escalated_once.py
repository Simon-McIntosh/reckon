"""Unanswered nudges stop, record their duty once, and show their session stalled."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from reckon import _store
from reckon.crew import directory, lead_decisions, lost_session_work, obligations, runs

PROJECT = "escalation-fixture"
ORIGIN = datetime(2026, 1, 1, tzinfo=UTC)


def changed_set(session, change):
    return [
        {
            "kind": "landing-refused",
            "run_id": f"run-{session}" if index == 0 else f"run-{session}-{index}",
            "plan": "work",
            "section": "delivery",
            "age_seconds": 0,
            "reason": "suite refused",
            "next_command": "repair the run",
        }
        for index in range(change + 1)
    ]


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
        tick=tick,
        emitted=emitted,
        reachable=reachable,
        root=tmp_path,
    )


def station_view(world, seconds):
    import json

    from reckon.crew import station_obligations

    store = SimpleNamespace(
        obligation_rows=list, station_value=lambda key: ORIGIN.isoformat()
    )
    path = station_obligations.export_snapshot(
        store,
        project=PROJECT,
        home=world.root,
        now=ORIGIN + timedelta(seconds=seconds),
        force=True,
    )
    return json.loads(path.read_text())["unanswered_obligations"]


def test_three_sessions_escalate_only_the_unanswered_owners(world):
    for change, at in enumerate((0, 600, 1800, 4200)):
        if at:
            obligations.note_nudge_action(
                PROJECT, "active", now=ORIGIN + timedelta(seconds=at - 1)
            )
        for session in ("active", "silent"):
            world.tick(session, at, items=changed_set(session, change))
        world.tick("unreachable", at)
    for at in (9000, 20000):
        obligations.note_nudge_action(
            PROJECT, "active", now=ORIGIN + timedelta(seconds=at - 1)
        )
        for session in ("active", "silent"):
            world.tick(session, at, items=changed_set(session, 3))
        world.tick("unreachable", at)
    records = {
        record["session"]: record for record in lost_session_work.stalled_work(PROJECT)
    }
    assert set(records) == {"silent", "unreachable"}
    assert lost_session_work.open_decisions() == []
    assert len(world.emitted["silent"]) == 3
    assert world.emitted["unreachable"] == []
    assert len(world.emitted["active"]) > 3
    assert len({row["set_digest"] for row in world.emitted["silent"]}) == 3
    assert records["silent"]["obligations"] == changed_set("silent", 3)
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
    assert {row["id"] for row in station_view(world, 20000)} == {
        row["id"] for row in records.values()
    }
    print(
        "silent: 4 content changes, 3 nudges, 1 station record; unreachable: 0 nudges, 1 station record; lead decisions: 0"
    )


def test_unreachable_timeout_has_an_exact_boundary_and_reuses_the_station_record(world):
    world.tick("unreachable", 0)
    world.tick("unreachable", 1799)
    assert lost_session_work.stalled_work(PROJECT) == []
    assert station_view(world, 1799) == []
    state = world.tick("unreachable", 1800)
    shown = station_view(world, 1800)
    assert len(shown) == 1 and shown[0]["session"] == "unreachable"
    assert shown[0]["recorded_at"] == (ORIGIN + timedelta(seconds=1800)).isoformat()
    path = lost_session_work._stalled_work_dir() / (
        state["station_record_id"] + ".json"
    )
    assert path.is_file(), "thirty minutes unreachable must record the unanswered set"
    before, stamp = path.read_bytes(), path.stat().st_mtime_ns
    world.tick("unreachable", 10000)
    assert path.read_bytes() == before and path.stat().st_mtime_ns == stamp
    assert station_view(world, 10000) == shown
    assert lost_session_work.open_decisions() == []


def test_a_silent_station_record_stays_single_when_its_owner_becomes_unreachable(world):
    for change, seconds in enumerate((0, 600, 1800, 4200)):
        world.tick("silent", seconds, items=changed_set("silent", change))
    record = lost_session_work.stalled_work(PROJECT)[0]
    path = lost_session_work._stalled_work_dir() / (record["id"] + ".json")
    before = path.read_bytes()
    stamp = path.stat().st_mtime_ns
    world.reachable["silent"] = False
    for seconds in (4400, 6199, 6200, 20000):
        state = world.tick("silent", seconds)
    assert runs.read_pointer("run-silent")["session"] == "silent"
    assert path.read_bytes() == before and path.stat().st_mtime_ns == stamp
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


def test_a_sessions_command_resets_the_unanswered_count(world):
    world.tick("silent", 0, items=changed_set("silent", 0))
    world.tick("silent", 600, items=changed_set("silent", 1))
    assert obligations.read_nudge_state(PROJECT, "silent")["unanswered_nudges"] == 2
    obligations.note_nudge_action(
        PROJECT, "silent", now=ORIGIN + timedelta(seconds=1199)
    )
    state = world.tick("silent", 1200, items=changed_set("silent", 2))
    assert state.get("classification") == "active", state
    assert state.get("unanswered_nudges") == 1
    assert state["backoff_step"] == 0
    assert lost_session_work.open_decisions() == []


def test_changed_set_inherits_three_unanswered_nudges(world):
    for change, seconds in enumerate((0, 600, 1800)):
        world.tick("silent", seconds, items=changed_set("silent", change))
    state = world.tick("silent", 4200, items=changed_set("silent", 3))
    print(
        f"CHANGED_SET nudges={len(world.emitted['silent'])} unanswered={state.get('unanswered_nudges')} stalled={state.get('stalled')}"
    )
    assert state.get("unanswered_nudges") == 3, state
    assert state.get("stalled") is True
    assert len(world.emitted["silent"]) == 3
    assert len(lost_session_work.stalled_work(PROJECT)) == 1
    assert lost_session_work.stalled_work(PROJECT)[0]["obligations"] == changed_set(
        "silent", 3
    )
    assert lost_session_work.open_decisions() == []


@pytest.mark.parametrize("session", ["silent", "unreachable"])
@pytest.mark.parametrize("surface", ["directory", "fleet"])
def test_directory_and_fleet_show_both_unanswered_sessions_stalled(
    world, monkeypatch, session, surface
):
    from reckon import fleet_index

    for change, seconds in enumerate((0, 600, 1800, 4200)):
        world.tick("silent", seconds, items=changed_set("silent", change))
        world.tick("unreachable", seconds)
    monkeypatch.setattr(directory, "_session_transcripts", lambda sessions: {})
    if surface == "directory":
        rows = directory.directory(PROJECT)["coordinators"]
        named = {row["session"]: row for row in rows}
        assert set(named) == {"active", "silent", "unreachable"}, named
        assert named["active"]["state"] != "stalled"
        observed = named[session]["state"] == "stalled"
        print(
            f"STALLED_PROBE session={session} surface=directory present=True stalled={observed}"
        )
        assert observed, named[session]
        assert named[session]["obligation_nudge"]["classification"] == session
    else:
        monkeypatch.setattr("reckon.serve.discover_plans", lambda *a: {"inventory": []})
        row = fleet_index.compute_project_row(world.root / "docs", PROJECT)
        assert row["project"] == PROJECT and row["live"] == 3, row
        observed = session in row.get("stalled_sessions", [])
        print(
            f"STALLED_PROBE session={session} surface=fleet live={row['live']} stalled={observed}"
        )
        assert observed, row
        assert "active" not in row["stalled_sessions"]


def test_a_silent_session_draws_no_fourth_nudge(world):
    for change, seconds in enumerate((0, 600, 1800, 4200)):
        world.tick("silent", seconds, items=changed_set("silent", change))
    count = len(world.emitted["silent"])
    print(f"SILENT_NUDGES={count}")
    assert count == 3


def test_a_pointerless_duty_is_recorded_once_without_routing(world, monkeypatch):
    from reckon.crew import plan_coordinator

    def refuse_routing(*args, **kwargs):
        raise AssertionError("recording an unanswered set must not route its work")

    monkeypatch.setattr(plan_coordinator, "resolve_plan_coordinators", refuse_routing)
    own = {"kind": "landing-refused", "run_id": "promoted-run", "age_seconds": 0}
    waiting = {"kind": "run-queued", "run_id": "waiting-run", "age_seconds": 9999}
    pointer = runs.pointer_path("run-unreachable").read_bytes()
    world.tick("unreachable", 0, items=[own, waiting])
    for seconds in (1800, 10000, 20000):
        world.tick("unreachable", seconds, items=[own, waiting])
    records = lost_session_work.stalled_work(PROJECT)
    assert len(records) == 1 and records[0]["obligations"] == [own]
    assert "routes" not in records[0]
    assert not runs.pointer_path("promoted-run").exists()
    assert runs.pointer_path("run-unreachable").read_bytes() == pointer
    assert lost_session_work.open_decisions() == []


def test_recorded_duties_are_not_raised_again_by_the_lost_session_pass(
    world, monkeypatch
):
    world.tick("unreachable", 0)
    world.tick("unreachable", 1800)
    pointer = runs.pointer_path("run-unreachable").read_bytes()
    recorded = lost_session_work.stalled_work(PROJECT)
    monkeypatch.setattr(
        lost_session_work,
        "_already_promoted",
        lambda pointer: pytest.fail("a recorded duty must not be reconsidered"),
    )
    result = lost_session_work.raise_lost_session_work(
        [runs.read_pointer("run-unreachable")],
        answers=[{"session": "unreachable", "lost": True}],
        moment=ORIGIN + timedelta(seconds=20000),
    )
    assert result["written"] == [] and result["errors"] == []
    assert lost_session_work.open_decisions() == []
    assert lost_session_work.set_aside_work() == []
    assert lost_session_work.stalled_work(PROJECT) == recorded
    assert runs.pointer_path("run-unreachable").read_bytes() == pointer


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
    assert len(records) == 1, "losing the follower must not lose the recording clock"
    assert records[0]["session"] == "unreachable"
    assert lost_session_work.open_decisions() == []


def test_a_command_before_the_first_nudge_does_not_answer_that_nudge(world):
    obligations.note_nudge_action(PROJECT, "silent", now=ORIGIN - timedelta(seconds=1))
    for change, seconds in enumerate((0, 600, 1800, 4200)):
        world.tick("silent", seconds, items=changed_set("silent", change))
    world.tick("silent", 4201, items=changed_set("silent", 3))
    assert len(world.emitted["silent"]) == 3
    assert lost_session_work.open_decisions() == []
    assert len(lost_session_work.stalled_work(PROJECT)) == 1
    assert obligations.read_nudge_state(PROJECT, "silent")["nudge"] is None


@pytest.mark.parametrize("delivered", [True, False])
def test_a_live_host_can_confirm_its_first_delivery(world, monkeypatch, delivered):
    from reckon.crew import station_obligations

    world.reachable["silent"] = None
    monkeypatch.setattr(station_obligations, "live_host_sessions", lambda _: {"silent"})
    for seconds, change in ((0, 0), (1, 0), (600, 1), (1800, 2), (1801, 2), (4200, 3)):
        world.tick(
            "silent", seconds, deliver=delivered, items=changed_set("silent", change)
        )
    state = obligations.read_nudge_state(PROJECT, "silent")
    assert len(world.emitted["silent"]) == (3 if delivered else 0)
    assert state["classification"] == ("silent" if delivered else "unreachable")
    assert state["stalled"] is True
    assert lost_session_work.open_decisions() == []
    assert len(lost_session_work.stalled_work(PROJECT)) == 1


def test_a_released_follower_does_not_revive_its_recorded_session(world, monkeypatch):
    world.reachable["silent"] = False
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


def test_unchanged_readings_do_not_consume_the_unanswered_content_count(world):
    for seconds in (0, 600, 1800, 4200):
        state = world.tick("silent", seconds)
    assert state["unanswered_nudges"] == 1
    assert not state.get("stalled")
    assert lost_session_work.stalled_work(PROJECT) == []


def test_emptying_the_set_does_not_answer_its_nudges(world):
    world.tick("silent", 0, items=changed_set("silent", 0))
    world.tick("silent", 600, items=changed_set("silent", 1))
    state = world.tick("silent", 1200, items=[])
    assert state["unanswered_nudges"] == 2
    state = world.tick("silent", 1800, items=changed_set("silent", 2))
    assert state["unanswered_nudges"] == 3
    state = world.tick("silent", 4200, items=changed_set("silent", 3))
    assert state["stalled"] and len(world.emitted["silent"]) == 3


def test_acknowledging_an_owed_run_resets_the_unanswered_count(world, monkeypatch):
    import json

    from reckon.cli import main

    for session in ("silent", "active"):
        world.tick(session, 0, items=changed_set(session, 0))
        world.tick(session, 600, items=changed_set(session, 1))
    other = obligations.read_nudge_state(PROJECT, "active")
    monkeypatch.setattr(
        obligations, "_utc_now", lambda: ORIGIN + timedelta(seconds=1199)
    )
    result = CliRunner().invoke(
        main,
        [
            "crew",
            "ack",
            "--run",
            "run-silent",
            "--project",
            PROJECT,
            "--reason",
            "waiting for a peer",
            "--until",
            (ORIGIN + timedelta(days=1)).isoformat(),
        ],
    )
    assert result.exit_code == 0, result.output
    assert (
        json.loads(result.output)["acknowledgement"]["reason"] == "waiting for a peer"
    )
    assert (
        runs.read_pointer("run-silent")[runs.ACKNOWLEDGEMENT_FIELD]["reason"]
        == "waiting for a peer"
    )
    state = world.tick("silent", 1200, items=changed_set("silent", 2))
    assert state["classification"] == "active" and state["unanswered_nudges"] == 1
    assert obligations.read_nudge_state(PROJECT, "active") == other


def test_a_recorded_session_keeps_its_clock_after_harness_evidence_disappears(world):
    world.tick("silent", 0)
    assert obligations.read_nudge_state(PROJECT, "silent")["known_session"]
    world.reachable["silent"] = None
    world.tick("silent", 60)
    world.tick("silent", 1859)
    assert lost_session_work.stalled_work(PROJECT) == []
    state = world.tick("silent", 1860)
    assert state["stalled"] and state["classification"] == "unreachable"
    assert len(world.emitted["silent"]) == 1
    assert len(lost_session_work.stalled_work(PROJECT)) == 1


@pytest.mark.parametrize("owner", ["admission-service", "unknown-owner", ""])
def test_a_non_session_owner_never_enters_the_unreachable_clock(world, owner):
    if owner == "admission-service":
        world.reachable[owner] = True
    own = {"kind": "landing-refused", "run_id": "unowned-run", "age_seconds": 0}
    for seconds in (0, 1800, 7200):
        state = world.tick(owner, seconds, items=[own])
        assert state == {}
    claimed = obligations.claim_obligation_nudge(PROJECT, owner, 1)
    assert claimed is False
    assert lost_session_work.stalled_work(PROJECT) == []
    print(f"NON_SESSION owner={owner!r} state={state} claimed={claimed} records=0")


def _save_delivery_schedule(session):
    fields = (
        "item_keys",
        "set_digest",
        "rows_this_hour",
        "last_nudge",
        "nudged_digest",
        "backoff_step",
        "sequence",
        "nudge",
        "delivered_nudge_id",
        "acted_at",
        "last_action_seen",
        "action_pending",
    )
    current = obligations.read_nudge_state(PROJECT, session)
    saved = {key: current[key] for key in fields if key in current}
    if saved.get("nudge"):
        saved["nudge"] = {
            key: value
            for key, value in saved["nudge"].items()
            if key not in {"classification", "content_changed"}
        }
    assert "known_session" not in saved
    _store.write_json_atomically(obligations._nudge_path(PROJECT, session), saved)
    return saved


@pytest.mark.parametrize("row_state", ["delivered", "pending", "cleared"])
def test_a_confirmed_saved_schedule_survives_loss_of_owner_evidence(
    world, monkeypatch, row_state
):
    from reckon.crew import station_obligations

    world.tick("silent", 0)
    if row_state == "pending":
        world.tick("silent", 60, deliver=False, items=changed_set("silent", 1))
    elif row_state == "cleared":
        world.tick("silent", 60, items=[])
    saved = _save_delivery_schedule("silent")
    assert saved["delivered_nudge_id"] == 1
    assert len(world.emitted["silent"]) == 1
    world.reachable["silent"] = None
    monkeypatch.setattr(station_obligations, "live_host_sessions", lambda _: set())
    world.tick("silent", 120)
    world.tick("silent", 1919)
    assert station_view(world, 1919) == []
    state = world.tick("silent", 1920)
    shown = station_view(world, 1920)
    print(
        f"UPGRADE saved={row_state} receipt={saved['delivered_nudge_id']} "
        f"sequence={saved['sequence']} records={len(shown)}"
    )
    assert len(shown) == 1, "confirmed saved sessions must record after thirty minutes"
    assert shown[0]["recorded_at"] == (ORIGIN + timedelta(seconds=1920)).isoformat()
    assert state["known_session"] and state["stalled"]
    assert state["nudge"] is None
    assert "silent" in obligations.stalled_obligation_sessions(PROJECT)
    assert (
        obligations.claim_obligation_nudge(PROJECT, "silent", saved["sequence"])
        is False
    )
    assert len(world.emitted["silent"]) == 1
    world.tick("silent", 10000)
    assert station_view(world, 10000) == shown
    assert lost_session_work.open_decisions() == []


def test_a_saved_row_without_a_receipt_does_not_confirm_a_session(world, monkeypatch):
    from reckon.crew import station_obligations

    world.tick("silent", 0, deliver=False)
    saved = _save_delivery_schedule("silent")
    assert saved["nudge"] and "delivered_nudge_id" not in saved
    world.reachable["silent"] = None
    monkeypatch.setattr(station_obligations, "live_host_sessions", lambda _: set())
    before = obligations._nudge_path(PROJECT, "silent").read_bytes()
    for seconds in (120, 1920, 10000):
        state = world.tick("silent", seconds)
        assert not state.get("known_session")
    assert obligations._nudge_path(PROJECT, "silent").read_bytes() == before
    assert lost_session_work.stalled_work(PROJECT) == []
    claimed = obligations.claim_obligation_nudge(PROJECT, "silent", 1)
    assert claimed is False
    print(f"UNCONFIRMED receipt=absent claimed={claimed} records=0")


def test_a_service_owner_is_not_migrated_from_a_retained_receipt(world):
    saved = dict(world.tick("silent", 0))
    saved.pop("known_session")
    saved["nudge"] = {**saved["nudge"], "session": "admission-service"}
    _store.write_json_atomically(
        obligations._nudge_path(PROJECT, "admission-service"), saved
    )
    world.reachable["admission-service"] = True
    for seconds in (0, 1800, 7200):
        state = world.tick("admission-service", seconds)
        assert not state.get("known_session")
    assert lost_session_work.stalled_work(PROJECT) == []
    claimed = obligations.claim_obligation_nudge(PROJECT, "admission-service", 1)
    assert claimed is False
    print(f"SERVICE_RECEIPT claimed={claimed} records=0")
