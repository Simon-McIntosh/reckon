"""An owed digest speaks on content changes and records prolonged silence once."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from reckon import crew_follow_commands as follow
from reckon.crew import obligation_snapshot as snapshot
from reckon.crew import obligations, runs, station_obligations, station_store
from reckon.mcp_views import serve_crew_view

PROJECT = "changed-content-fixture"
SESSION = "owing-session"
ORIGIN = datetime(2026, 1, 1, tzinfo=UTC)


def duty(run="refused-run", age=0):
    return {
        "kind": "landing-refused",
        "run_id": run,
        "reason": "red suite",
        "age_seconds": age,
        "next_command": f"repair {run}",
    }


@pytest.fixture(params=["station", "snapshot"])
def world(request, isolated_reckon_home, monkeypatch, tmp_path):
    current = {"time": 0, "duties": [duty()]}
    notices = follow._ObligationNudges(PROJECT, SESSION, clock=lambda: current["time"])
    runtime = tmp_path / "runtime"
    monkeypatch.setenv(
        "XDG_RUNTIME_DIR",
        str(runtime if request.param == "station" else tmp_path / "absent"),
    )
    monkeypatch.setattr(
        snapshot, "_utc_now", lambda: ORIGIN + timedelta(seconds=current["time"])
    )
    monkeypatch.setattr(
        snapshot, "fleet_state", lambda *a, **k: SimpleNamespace(findings=[])
    )
    monkeypatch.setattr(
        snapshot,
        "payload_for",
        lambda state, session: {
            "project": PROJECT,
            "session": session,
            "obligations": current["duties"] if session == SESSION else [],
            "acknowledged": [],
            "summary": {
                "count": obligations.owed_count(current["duties"])
                if session == SESSION
                else 0
            },
        },
    )
    monkeypatch.setattr(station_obligations, "follower_rows", lambda project: [])
    monkeypatch.setattr(
        station_obligations,
        "live_host_sessions",
        lambda project: {SESSION, "other-session"},
    )
    monkeypatch.setattr(station_obligations, "_station_producer", lambda store: {})
    store = station_store.StationStore(runtime)

    def tick(seconds, duties=None):
        current["time"] = seconds
        if duties is not None:
            current["duties"] = duties
        for item in current["duties"]:
            path = runs.pointer_path(item["run_id"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "run_id": item["run_id"],
                        "project": PROJECT,
                        "session": SESSION,
                        "phase": "blocked",
                    }
                )
            )
        obligations.schedule_obligation_nudge(
            {"project": PROJECT, "session": SESSION, "obligations": current["duties"]},
            now=ORIGIN + timedelta(seconds=seconds),
        )
        return notices.poll()

    def station(seconds):
        current["time"] = seconds
        now = ORIGIN + timedelta(seconds=seconds)
        station_obligations.refresh(
            store, project=PROJECT, changed=True, now=now, inputs={}
        )
        store.heartbeat(now=now)
        station_obligations.export_snapshot(
            store,
            project=PROJECT,
            home=obligations.crew_home(),
            now=now,
            force=True,
        )
        answer = snapshot.read_station_answer(PROJECT, SESSION, now=now)
        assert answer is not None and answer["source"] == request.param
        assert answer["payload"]["project"] == PROJECT
        view = serve_crew_view("obligations", project=PROJECT, session=SESSION)
        assert view["ok"], view
        records = [
            row
            for row in view["obligations"]
            if row["kind"] == "unanswered-obligations"
        ]
        assert all(row["informational"] and row["owed"] is False for row in records)
        assert all(not obligations.duty_is_owed(row) for row in records)
        assert view["summary"]["count"] == obligations.owed_count(current["duties"])
        assert obligations._nudge_items({"obligations": records}) == []
        other = serve_crew_view("obligations", project=PROJECT, session="other-session")
        assert other["ok"] and other["obligations"] == [], other
        return [row["record"] for row in records]

    try:
        yield SimpleNamespace(tick=tick, station=station, home=isolated_reckon_home)
    finally:
        store.close()


def test_unchanged_set_draws_once_in_three_hours_then_new_content_draws(world):
    rows = world.tick(0)
    assert len(rows) == 1
    for seconds in range(60, 10801, 60):
        repeated = world.tick(seconds, [duty(age=seconds)])
        assert repeated == [], f"unchanged set redrawn at {seconds}s: {repeated}"
    records = world.station(10800)
    assert len(records) == 1
    assert records[0]["recorded_at"] == (ORIGIN + timedelta(hours=2)).isoformat()
    changed = world.tick(10801, [duty(age=10801), duty("new-run")])
    assert len(changed) == 1 and changed[0]["counts"] == {"landing-refused": 2}
    assert changed[0]["set_digest"] != rows[0]["set_digest"]
    assert list((world.home / "crew" / "decisions").glob("*.json")) == []
    print("unchanged 3h: 1 nudge; station at 2h: 1 record; new item: 1 nudge; lead: 0")


def test_station_record_has_exact_boundary_and_is_not_rewritten(world):
    assert len(world.tick(0)) == 1
    world.tick(7199)
    assert world.station(7199) == []
    world.tick(7200)
    records = world.station(7200)
    assert len(records) == 1
    files = list((world.home / "crew" / "stalled-obligations").glob("*.json"))
    assert len(files) == 1
    before = files[0].stat().st_mtime_ns
    world.tick(10800)
    assert world.station(10800) == records
    assert files[0].stat().st_mtime_ns == before


def test_changed_content_starts_its_own_two_hour_clock(world):
    first = world.tick(0)[0]
    changed = world.tick(7199, [duty(), duty("new-run")])[0]
    assert changed["set_digest"] != first["set_digest"]
    assert world.tick(7200) == []
    assert world.station(7200) == []
    assert world.tick(14398) == []
    assert world.station(14398) == []
    assert world.tick(14399) == []
    assert world.station(14399)[0]["set_digest"] == changed["set_digest"]


def test_acknowledged_set_never_becomes_an_unanswered_station_record(world):
    assert len(world.tick(0)) == 1
    assert world.tick(7200, [{**duty(), "acknowledged": True}]) == []
    assert world.station(10800) == []


def test_session_action_does_not_repeat_content_or_record_it_as_unanswered(world):
    assert len(world.tick(0)) == 1
    obligations.note_nudge_action(
        PROJECT, SESSION, now=ORIGIN + timedelta(seconds=3600)
    )
    assert world.tick(7200) == []
    assert world.station(10800) == []
    assert len(world.tick(10801, [duty(), duty("new-run")])) == 1
