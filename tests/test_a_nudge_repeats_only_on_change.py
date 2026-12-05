"""An owed digest speaks on content changes and records prolonged silence once."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from reckon import crew_follow_commands as follow
from reckon.crew import obligations, station_obligations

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


@pytest.fixture
def world(isolated_reckon_home):
    current = {"time": 0, "duties": [duty()]}
    notices = follow._ObligationNudges(PROJECT, SESSION, clock=lambda: current["time"])

    def tick(seconds, duties=None):
        current["time"] = seconds
        if duties is not None:
            current["duties"] = duties
        obligations.schedule_obligation_nudge(
            {"project": PROJECT, "session": SESSION, "obligations": current["duties"]},
            now=ORIGIN + timedelta(seconds=seconds),
        )
        return notices.poll()

    def station(seconds):
        store = SimpleNamespace(
            obligation_rows=list, station_value=lambda key: ORIGIN.isoformat()
        )
        path = station_obligations.export_snapshot(
            store,
            project=PROJECT,
            home=isolated_reckon_home,
            now=ORIGIN + timedelta(seconds=seconds),
            force=True,
        )
        return json.loads(path.read_text()).get("unanswered_obligations", [])

    return SimpleNamespace(tick=tick, station=station, home=isolated_reckon_home)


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
