"""The producer schedules a session's whole owed set and its pane draws once."""

import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from reckon import crew_follow_commands as follow
from reckon.crew import harness_sessions, obligations, station_obligations, ticker
from reckon.crew import obligation_snapshot as snapshot

PROJECT = "nudge-fixture"
SESSION = "owing-session"
ORIGIN = datetime(2026, 1, 1, tzinfo=UTC)


def duty(kind="landing-refused", run="refused-run", age=0, **extra):
    return {
        "kind": kind,
        "run_id": run,
        "age_seconds": age,
        "reason": f"cause for {run}",
        "next_command": f"repair {run}",
        **extra,
    }


@pytest.fixture
def producer(monkeypatch, isolated_reckon_home):
    # Schedule cases keep their owner active; silence has its own integration cases.
    monkeypatch.setattr(
        obligations, "_nudge_session_classification", lambda *a, **k: "active"
    )
    directory = harness_sessions.sessions_dir()
    directory.mkdir(parents=True)
    (directory / "coordinator.json").write_text(
        json.dumps({"sessionId": SESSION, "pid": os.getpid()})
    )
    current = {"duties": [], "time": 0}
    state = SimpleNamespace(findings=[])
    monkeypatch.setattr(snapshot, "fleet_state", lambda *a, **k: state)
    monkeypatch.setattr(
        snapshot,
        "payload_for",
        lambda state, session: {
            "project": PROJECT,
            "session": session,
            "obligations": current["duties"] if session == SESSION else [],
            "acknowledged": [duty(run="acknowledged")],
            "summary": {},
        },
    )
    monkeypatch.setattr(follow._SNAPSHOT_READER, "read_station_answer", lambda *a: None)
    monkeypatch.setattr(
        follow._SNAPSHOT_READER, "without_departed_run_duties", lambda payload: payload
    )
    notices_type = (
        getattr(follow, "_ObligationNudges", None) or follow._PlanReviewNotices
    )
    notices = notices_type(PROJECT, SESSION, clock=lambda: current["time"])
    other = notices_type(PROJECT, "other-session", clock=lambda: current["time"])

    def tick(seconds, duties=None):
        current["time"] = seconds
        if duties is not None:
            current["duties"] = duties
        now = ORIGIN + timedelta(seconds=seconds)
        snapshot.sweep(
            PROJECT,
            sessions=[SESSION, "other-session"],
            producer={},
            stream_offset=0,
            transition_fired=True,
            now=now,
        )
        return notices.poll()

    return SimpleNamespace(tick=tick, other=other, current=current, notices=notices)


def test_a_refused_landing_reaches_only_its_owing_pane(producer):
    rows = producer.tick(0, [duty(age=123)])
    assert len(rows) == 1, rows
    row = rows[0]
    path = follow.follower_row_path(session=SESSION)
    assert path.feed(row, now=0) == [row]
    assert follow.follower_row_path(session="other-session").feed(row, now=0) == []
    line = ticker.Ticker(width=240, color=False).render(row)
    assert len(line) <= 240
    for value in (
        "1 landing-refused",
        "123s",
        "crew view obligations",
        SESSION,
        "refused-run",
        "cause for refused-run",
        "repair refused-run",
    ):
        assert value in line, line
    assert producer.other.poll() == []
    assert producer.tick(30) == []


def test_a_mixed_set_names_every_refusal_and_blocked_review(producer):
    rows = producer.tick(
        0,
        [
            duty(age=800),
            duty("review-blocked", "blocked-review", age=700),
            duty("review-missing", "delivered-run", age=610),
        ],
    )
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["counts"] == {
        "landing-refused": 1,
        "review-blocked": 1,
        "review-missing": 1,
    }
    assert row["oldest_age_seconds"] == 800
    assert {item["run_id"] for item in row["urgent"]} == {
        "refused-run",
        "blocked-review",
    }
    line = ticker.Ticker(width=400, color=False).render(row)
    assert len(line) <= 400
    for run in ("refused-run", "blocked-review"):
        assert run in line and f"cause for {run}" in line and f"repair {run}" in line


@pytest.mark.parametrize("width", [120, 180, 240, 400])
@pytest.mark.parametrize("urgent_count", [1, 4])
@pytest.mark.parametrize("color", [False, True])
def test_a_nudge_with_long_urgent_details_stays_on_one_pane_line(
    producer, width, urgent_count, color
):
    items = [
        duty(
            "landing-refused" if index % 2 == 0 else "review-blocked",
            run=f"urgent-{index}-" + "long-run-name-" * 20,
            age=800,
            reason="review finding " * 30 + "\ncontinued cause",
            next_command="reckon crew repair " + "argument-" * 40 + "\t--check",
        )
        for index in range(urgent_count)
    ]
    row = producer.tick(0, items)[0]
    row["list_command"] += "-long-session-name" * 20
    grid = ticker.Ticker(width=width, color=color)
    line = grid.render(row)
    assert len(line) <= grid.width, (grid.width, len(line), line)
    assert len(line.splitlines()) == 1 and "\t" not in line, repr(line)
    assert line.startswith("owed ") and "oldest 800s" in line, line
    assert "widen pane for listing command" in line, line
    assert "--session" not in line, line
    assert len(row["urgent"]) == urgent_count


@pytest.mark.parametrize(
    "kind,grace",
    [
        ("blocked", 300),
        ("needs-help", 300),
        ("review-blocked", 300),
        ("review-missing", 600),
        ("review-ready", 600),
        ("review-awaiting-promotion", 600),
        ("plan-review-unanswered", 600),
        ("promotion-failed", 0),
    ],
)
def test_each_kind_waits_for_its_grace(producer, kind, grace):
    if grace:
        assert producer.tick(0, [duty(kind, age=grace - 1)]) == []
    assert len(producer.tick(30, [duty(kind, age=grace)])) == 1


def test_an_unchanged_set_never_repeats_as_simulated_time_advances(producer):
    rows = producer.tick(0, [duty()])
    assert len(rows) == 1
    first = rows[0]
    at = 0
    for interval in (600, 1200, 2400, 4800, 7200, 7200):
        assert producer.tick(at + interval - 1) == []
        at += interval
        assert producer.tick(at) == []
    state = obligations.read_nudge_state(PROJECT, SESSION)
    assert state["sequence"] == 1
    assert state["set_digest"] == first["set_digest"]


def test_changes_coalesce_without_redrawing_the_resulting_set(producer):
    assert len(producer.tick(0, [duty()])) == 1
    assert producer.tick(10, [duty(), duty(run="another")]) == []
    assert producer.tick(20, [duty(), duty(run="another"), duty(run="third")]) == []
    rows = producer.tick(60)
    assert len(rows) == 1 and rows[0]["counts"] == {"landing-refused": 3}
    assert obligations.read_nudge_state(PROJECT, SESSION)["backoff_step"] == 1
    assert producer.tick(60 + 1199) == []
    assert producer.tick(60 + 1200) == []
    changed = [duty(run=run) for run in ("refused-run", "another", "third", "fourth")]
    rows = producer.tick(1320, changed)
    assert len(rows) == 1 and rows[0]["counts"] == {"landing-refused": 4}
    assert producer.tick(1380) == []


def test_an_hour_of_changes_is_capped_and_the_cap_expires(producer):
    emitted = []
    for at in range(0, 3600, 10):
        emitted.extend(
            producer.tick(at, [duty(run=f"run-{n}") for n in range(at // 10 + 1)])
        )
    assert len(emitted) == 3
    assert [row["observed_at"] for row in emitted] == [
        (ORIGIN + timedelta(seconds=at)).isoformat() for at in (0, 60, 120)
    ]
    assert len(producer.tick(3600)) == 1


def test_a_shrinking_set_changes_content_without_implying_session_action(producer):
    assert len(producer.tick(0, [duty(), duty(run="answered")])) == 1
    assert producer.tick(600) == []
    rows = producer.tick(4000, [duty()])
    assert len(rows) == 1 and rows[0]["counts"] == {"landing-refused": 1}
    state = obligations.read_nudge_state(PROJECT, SESSION)
    assert state["backoff_step"] == 1 and state["unanswered_nudges"] == 2
    assert producer.tick(4599) == []
    assert producer.tick(4600) == []
    assert producer.tick(11800) == []
    assert obligations.read_nudge_state(PROJECT, SESSION)["unanswered_nudges"] == 2


def test_a_recorded_action_does_not_redraw_an_unchanged_set(producer):
    assert len(producer.tick(0, [duty()])) == 1
    assert len(producer.tick(60, [duty(run="different-run")])) == 1
    assert obligations.read_nudge_state(PROJECT, SESSION)["backoff_step"] == 1
    assert producer.tick(600) == []
    obligations.note_nudge_action(
        PROJECT, SESSION, now=ORIGIN + timedelta(seconds=1000)
    )
    assert producer.tick(1199) == []
    assert producer.tick(1200) == []
    state = obligations.read_nudge_state(PROJECT, SESSION)
    assert state["backoff_step"] == 0
    assert state["sequence"] == 2
    assert len(producer.tick(1800, [duty(run="new-run")])) == 1
    assert producer.tick(2400) == []


@pytest.mark.parametrize(
    "items",
    [
        [],
        [duty(acknowledged=True)],
        [duty("run-queued", age=9999)],
        [duty("scope-held", age=9999)],
        [duty(actionable=False)],
        [duty("no-reader", informational=True)],
    ],
)
def test_idle_acknowledged_and_no_action_sets_never_nudge(producer, items):
    assert producer.tick(0, items) == []
    assert producer.tick(9999) == []


def test_a_rearmed_follower_does_not_repeat_a_claimed_nudge(producer):
    assert len(producer.tick(0, [duty()])) == 1
    replacement = follow._ObligationNudges(PROJECT, SESSION, clock=lambda: 60)
    assert replacement.poll() == []
    state = obligations.read_nudge_state(PROJECT, SESSION)
    assert state["set_digest"] and state["last_nudge"] == ORIGIN.timestamp()
    assert state["rows_this_hour"] == [ORIGIN.timestamp()]
    assert state["backoff_step"] == 0


def test_station_refresh_schedules_the_same_nudge_owner(producer, monkeypatch):
    class Store:
        root = "station-fixture"
        row = None

        def read_obligation(self, session):
            return self.row

        def write_obligation(self, session, payload, **kwargs):
            self.row = {"payload": payload}

    store = Store()
    producer.current["duties"] = [duty()]
    monkeypatch.setattr(station_obligations, "follower_rows", lambda project: [])
    monkeypatch.setattr(
        station_obligations, "live_host_sessions", lambda project: {SESSION}
    )
    monkeypatch.setattr(station_obligations, "_station_producer", lambda store: {})
    monkeypatch.setattr(station_obligations, "_drop_absent", lambda *args: [])
    station_obligations._REFRESHES.clear()
    station_obligations.refresh(store, project=PROJECT, now=ORIGIN, inputs={})
    state = obligations.read_nudge_state(PROJECT, SESSION)
    assert state["nudge"]["counts"] == {"landing-refused": 1}
    assert state["set_digest"]


def test_observation_clocks_do_not_change_the_owed_set(producer):
    first = duty(observed_at=ORIGIN.isoformat())
    assert len(producer.tick(0, [first])) == 1
    later = duty(age=123, observed_at=(ORIGIN + timedelta(seconds=123)).isoformat())
    assert producer.tick(123, [later]) == []
    assert producer.tick(600, [later]) == []
    assert producer.tick(10800, [later]) == []
    assert obligations.read_nudge_state(PROJECT, SESSION)["sequence"] == 1


def test_replacing_an_item_does_not_count_as_session_action(producer):
    assert len(producer.tick(0, [duty()])) == 1
    assert len(producer.tick(60, [duty(run="different-run")])) == 1
    assert obligations.read_nudge_state(PROJECT, SESSION)["backoff_step"] == 1


@pytest.mark.parametrize(
    "kind", ["review-refused", "review-dispatch-refused", "blocked", "needs-help"]
)
def test_blocked_review_vocabularies_carry_cause_and_remedy(producer, kind):
    rows = producer.tick(0, [duty(kind, "review-run", age=300)])
    assert len(rows) == 1
    assert rows[0]["urgent"] == [
        {
            "run_id": "review-run",
            "reason": "cause for review-run",
            "next_command": "repair review-run",
        }
    ]


def test_a_clock_derived_remedy_does_not_change_the_owed_set(producer):
    remedy = {"session": SESSION, "dispatch": "dispatch the review"}
    first = duty(
        "review-missing",
        age=700,
        overdue_remedy=remedy,
        next_command=snapshot._render_overdue_remedy(remedy, age=700, now=ORIGIN),
    )
    later = duty(
        "review-missing",
        age=760,
        overdue_remedy=remedy,
        next_command=snapshot._render_overdue_remedy(
            remedy, age=760, now=ORIGIN + timedelta(seconds=60)
        ),
    )
    assert first["next_command"] != later["next_command"]
    assert len(producer.tick(0, [first])) == 1
    assert producer.tick(60, [later]) == []
