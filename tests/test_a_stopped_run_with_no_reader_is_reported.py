"""Every project session sees stopped work until an ordinary reader covers it."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from reckon.crew import obligation_snapshot, station, station_obligations, station_store

PROJECT = "reader-fixture"
SESSIONS = ("first-reader", "second-reader")
KIND = "stopped-runs-without-reader"


@pytest.fixture
def fleet(tmp_path, monkeypatch, isolated_reckon_home):
    now = datetime.now(UTC)
    home = isolated_reckon_home / "crew"
    store = station_store.StationStore(tmp_path / "station")
    states = {
        run: {"run_id": run, "project": PROJECT, "state": "blocked"}
        for run in ("r-read", "r-unread")
    }
    monkeypatch.setattr(store, "tick", lambda **kwargs: None)
    monkeypatch.setattr(store, "classify_tick", lambda **kwargs: dict(states))
    monkeypatch.setattr(
        store, "pointer_fields", lambda: {run: dict(row) for run, row in states.items()}
    )
    live = set(SESSIONS)
    monkeypatch.setattr(
        station_obligations,
        "follower_rows",
        lambda project: [
            {"session": session, "live": True} for session in sorted(live)
        ],
    )
    monkeypatch.setattr(
        station_obligations, "live_host_sessions", lambda project: set()
    )
    monkeypatch.setattr(station, "_sessions_to_sweep", lambda pointers: [])
    monkeypatch.setattr(
        station.recovery_watch, "_ledger_run_id_reader", lambda project: set
    )

    # The ordinary derivation is held steady; the station must compare its
    # already classified fleet with those published duties on every tick.
    def publish(store, *, project, home, changed=True, now=None, submit=None):
        if submit is not None:
            submit(project, home=home, changed=changed, moment=now)

    monkeypatch.setattr(station_obligations, "publish", publish)
    for session in SESSIONS:
        payload = {
            "project": PROJECT,
            "session": session,
            "obligations": (
                [{"kind": "landing-refused", "run_id": "r-read", "age_seconds": 0}]
                if session == SESSIONS[0]
                else []
            ),
            "acknowledged": [],
            "summary": {
                "count": int(session == SESSIONS[0]),
                "oldest_age_seconds": 0,
                "unreconciled_runs": 0,
            },
        }
        document = obligation_snapshot.document_for(
            payload,
            computed_at=now,
            stream_offset=0,
            producer=station_obligations._station_producer(store),
            findings=[],
        )
        store.write_obligation(
            session, {"identity": session, "document": document}, changed_at=now
        )
    producer = station.Station(store, home=home, projects=lambda: {PROJECT: tmp_path})

    def tick(seconds=0):
        producer.tick(now=now + timedelta(seconds=seconds))
        producer.duties.drain(timeout=10)
        assert not producer.duties.in_flight(), "the tick's duty publication completed"

    yield store, tick, states, live, home
    producer.duties.drain(timeout=10)
    store.close()


def _document(store, session):
    return station_obligations.stored_document(store.read_obligation(session))


def _reports(store, session):
    return [
        row for row in _document(store, session)["obligations"] if row["kind"] == KIND
    ]


def _read(store, run):
    stored = store.read_obligation(SESSIONS[0])
    document = _document(store, SESSIONS[0])
    document["obligations"].append(
        {"kind": "blocked", "run_id": run, "age_since": document["computed_at"]}
    )
    store.write_obligation(
        SESSIONS[0],
        {**stored["payload"], "document": document},
        changed_at=datetime.now(UTC),
    )


def test_every_live_session_sees_only_the_unread_stopped_run_and_then_clears(fleet):
    store, tick, _, _, home = fleet
    tick()
    for session in SESSIONS:
        reports = _reports(store, session)
        assert len(reports) == 1, {
            "session": session,
            "unread_run": "r-unread",
            "reports": reports,
        }
        assert reports[0]["run_ids"] == ["r-unread"]
        assert "r-unread" in reports[0]["detail"]
        assert _document(store, session)["summary"]["count"] == len(
            _document(store, session)["obligations"]
        )
    tick(1)
    assert _reports(store, SESSIONS[0])[0]["run_ids"] == ["r-unread"], (
        "the report is not its own reader"
    )
    _read(store, "r-unread")
    tick(2)
    assert all(not _reports(store, session) for session in SESSIONS)
    exported = json.loads(
        obligation_snapshot.station_snapshot_path(PROJECT, home=home).read_text()
    )
    assert all(
        not any(row["kind"] == KIND for row in doc["obligations"])
        for doc in exported["sessions"].values()
    )


def test_an_ended_sessions_obligation_is_not_a_reader(fleet):
    store, tick, _, live, _ = fleet
    live.remove(SESSIONS[0])
    tick()
    assert _reports(store, SESSIONS[1])[0]["run_ids"] == ["r-read", "r-unread"]


@pytest.mark.parametrize(
    "state", ["working", "waiting", "queued", "paused", "promoted"]
)
def test_work_that_needs_no_action_is_not_reported(fleet, state):
    store, tick, states, _, _ = fleet
    states["r-unread"]["state"] = state
    tick()
    assert all(not _reports(store, session) for session in SESSIONS)


def test_a_run_leaving_the_stopped_population_clears_the_report(fleet):
    store, tick, states, _, _ = fleet
    tick()
    assert _reports(store, SESSIONS[0])
    states["r-unread"]["state"] = "working"
    tick(1)
    assert all(not _reports(store, session) for session in SESSIONS)


@pytest.mark.parametrize("field", ["held_runs", "held_requests"])
def test_an_open_lead_decision_is_a_reader_and_answering_it_restores_the_report(
    fleet, field
):
    store, tick, _, _, home = fleet
    tick()
    assert _reports(store, SESSIONS[0])
    decisions = home / "decisions"
    decisions.mkdir(parents=True, exist_ok=True)
    record = dict.fromkeys(
        (
            "id",
            "project",
            "session",
            "plan",
            "section",
            "question",
            "context",
            "options",
            "recommended",
            "recorded_at",
            "choice",
            "held_requests",
            "held_sections",
        ),
        "",
    )
    record.update(id="reader-decision", project=PROJECT, **{field: ["r-unread"]})
    path = decisions / "reader-decision.json"
    path.write_text(json.dumps(record))
    tick(1)
    assert all(not _reports(store, session) for session in SESSIONS)
    record["choice"] = "retire"
    path.write_text(json.dumps(record))
    tick(2)
    assert all(
        _reports(store, session)[0]["run_ids"] == ["r-unread"] for session in SESSIONS
    )


def test_an_aggregate_obligation_counts_and_another_projects_row_does_not(fleet):
    store, tick, _, _, _ = fleet
    stored = store.read_obligation(SESSIONS[0])
    document = _document(store, SESSIONS[0])
    document["obligations"][0].update(run_id="", run_ids=["r-read", "r-unread"])
    store.write_obligation(
        SESSIONS[0],
        {**stored["payload"], "document": document},
        changed_at=datetime.now(UTC),
    )
    tick()
    assert all(not _reports(store, session) for session in SESSIONS)
    document["project"] = "another-project"
    store.write_obligation(
        SESSIONS[0],
        {**stored["payload"], "document": document},
        changed_at=datetime.now(UTC),
    )
    tick(1)
    assert _reports(store, SESSIONS[1])[0]["run_ids"] == ["r-read", "r-unread"]


def test_an_unchanged_unread_set_does_not_rewrite_the_record(fleet):
    store, tick, _, _, _ = fleet
    tick()
    assert _reports(store, SESSIONS[0])
    before = store.read_obligation(SESSIONS[0])
    tick(1)
    assert store.read_obligation(SESSIONS[0]) == before
