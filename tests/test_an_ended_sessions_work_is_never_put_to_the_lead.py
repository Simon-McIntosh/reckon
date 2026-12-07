"""Ended work reaches a coordinator or the queue, without a lead decision."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest

from reckon.crew import (
    lead_decisions,
    lost_session_work,
    obligation_snapshot,
    obligations,
    queue_admission,
    queue_landing,
    queue_view,
    runs,
    station_store,
)
from tests import test_a_landing_survives_a_moving_main as landing
from tests import test_an_orphaned_refusal_reaches_a_live_session as fixture
from tests import test_an_orphaned_refusal_skips_onlookers as orphan

chain_repo = fixture.chain_repo
delivery = landing.delivery


def _no_lead(project):
    decisions = lead_decisions.read_decisions(project)["decisions"]
    assert decisions == [], decisions


def _admit():
    return queue_admission.admit_once(
        config_for=lambda pointer: fixture.fixtures.CONFIG,
        launcher=lambda *args: pytest.fail("set-aside work must not launch"),
    )


def _aside(project):
    return queue_view.queue_view(project)["set_aside"]


def test_an_ended_refusal_is_set_aside_once_and_moves_to_a_dispatcher(
    chain_repo, tmp_path
):
    orphan._ended()
    orphan._refuse(chain_repo, "r-ended-review", fixture.ENDED_SESSION)
    _no_lead(fixture.PROJECT)
    for _ in range(2):
        _admit()
    row = next(
        row for row in _aside(fixture.PROJECT) if row["run_id"] == "r-ended-review"
    )
    assert row["status"] == "set-aside"
    assert fixture.REFUSAL_KIND in row["reason"]
    assert row["kind"] == "orphaned-refusal"
    assert row["next_command"]
    document = queue_view.queue_view(fixture.PROJECT)
    assert "r-ended-review" not in {row["run_id"] for row in document["requests"]}
    now = datetime.now(UTC)
    with station_store.StationStore(tmp_path / "station") as store:
        for offset in range(2):
            obligations.report_unread_stopped_runs(
                store, fixture.PROJECT, now=now + timedelta(minutes=offset)
            )
        events = [
            row
            for row in store.events(audience="station")
            if row["kind"] == "obligation-set-aside"
        ]
        assert len(events) == 1, events
        assert events[0]["run"] == "r-ended-review"
    fixture._record_session(fixture.PROJECT_SESSION, pid=os.getpid())
    fixture._queue(chain_repo, "r-live", session=fixture.PROJECT_SESSION)
    payload = obligations.obligations(fixture.PROJECT, fixture.PROJECT_SESSION)
    assert fixture._orphan_row(payload, "r-ended-review"), (
        payload,
        runs.read_pointer("r-ended-review"),
        obligations._classified_rows(fixture.PROJECT),
    )
    state = obligation_snapshot.fleet_state(fixture.PROJECT)
    published = obligation_snapshot.payload_for(state, fixture.PROJECT_SESSION)
    published_row = fixture._orphan_row(published, "r-ended-review")
    assert published_row is not None, (
        state.rows,
        state.pointers,
        state.orphan_live_sessions,
    )
    assert (
        published_row["reason"]
        == fixture._orphan_row(payload, "r-ended-review")["reason"]
    )
    assert _aside(fixture.PROJECT) == []
    assert runs.read_pointer("r-ended-review")["session"] == fixture.ENDED_SESSION
    _no_lead(fixture.PROJECT)


def test_lost_implement_work_is_adopted_by_plan_or_set_aside(chain_repo, monkeypatch):
    from reckon.crew import lost_sessions, plan_coordinator

    orphan._ended()
    fixture._record_session(fixture.PROJECT_SESSION, pid=os.getpid())
    for run_id, plan in (
        ("r-coordinated", fixture.fixtures.PLAN),
        ("r-adopt", "unowned-a"),
        ("r-retire", "unowned-b"),
    ):
        fixture._queue(chain_repo, run_id, session=fixture.ENDED_SESSION)
        pointer = runs.read_pointer(run_id)
        pointer.pop("failure", None)
        pointer.pop("failure_at", None)
        pointer["plan"] = plan
        pointer["node"]["plan"] = plan
        pointer["dispatch_options"]["plan"] = plan
        pointer["created_at"] = (datetime.now(UTC) - timedelta(hours=100)).isoformat()
        runs._write_json(runs.pointer_path(run_id), pointer)
    fixture._queue(chain_repo, "r-live", session=fixture.PROJECT_SESSION)
    # Hold the active dispatch outside admission's launch population.
    pointer = runs.read_pointer("r-live")
    pointer["phase"] = "working"
    runs._write_json(runs.pointer_path("r-live"), pointer)
    ownership = plan_coordinator.resolve_plan_coordinators(fixture.PROJECT)
    assert ownership["plans"][fixture.fixtures.PLAN]["live"] is True
    monkeypatch.setattr(
        lost_sessions,
        "live_process_sessions",
        lambda sessions: {fixture.PROJECT_SESSION},
    )
    for _ in range(2):
        # A scoped pass still discovers and routes the session's whole work.
        queue_admission.admit_once(
            run_id="r-adopt",
            config_for=lambda pointer: fixture.fixtures.CONFIG,
            launcher=lambda *args: pytest.fail("parked request launched"),
        )
        _no_lead(fixture.PROJECT)
    assert runs.read_pointer("r-coordinated")["session"] == fixture.PROJECT_SESSION
    items = obligations.obligations(fixture.PROJECT, fixture.PROJECT_SESSION)[
        "obligations"
    ]
    assert "r-coordinated" in {row["run_id"] for row in items}, items
    aside = _aside(fixture.PROJECT)
    assert {row["run_id"] for row in aside} == {"r-adopt", "r-retire"}, aside
    assert all(row["reason"] and row["next_command"] for row in aside)
    record = lost_session_work.set_aside_work()[0]
    result = lost_session_work.answer_decision(
        record["id"],
        {"r-adopt": {"action": "adopt", "session": fixture.PROJECT_SESSION}},
        answered_by=fixture.PROJECT_SESSION,
    )
    assert result["adopted"] == ["r-adopt"]
    assert {row["run_id"] for row in _aside(fixture.PROJECT)} == {"r-retire"}
    items = obligations.obligations(fixture.PROJECT, fixture.PROJECT_SESSION)[
        "obligations"
    ]
    assert "r-adopt" in {row["run_id"] for row in items}, items
    lost_session_work.answer_decision(
        record["id"],
        {"r-retire": {"action": "retire"}},
        answered_by=fixture.PROJECT_SESSION,
    )
    assert _aside(fixture.PROJECT) == []
    assert not runs.pointer_path("r-retire").exists()
    _no_lead(fixture.PROJECT)


def test_setting_aside_lost_work_does_not_hold_another_landing(delivery, monkeypatch):
    orphan._ended(landing.SESSION)
    pointer = {
        "run_id": "r-left-behind",
        "project": landing.PROJECT,
        "session": landing.SESSION,
        "phase": "queued",
        "role": "implement",
        "created_at": (datetime.now(UTC) - timedelta(hours=100)).isoformat(),
        "node": {"id": "left-behind", "plan": "unowned", "section": "work"},
    }
    runs._write_json(runs.pointer_path(pointer["run_id"]), pointer)
    lost_session_work.raise_lost_session_work(
        runs.list_live(), answers=[{"session": landing.SESSION, "lost": True}]
    )
    _no_lead(landing.PROJECT)
    landing._record(landing.RUN, head=delivery["head"], main_sha=delivery["base"])
    landed = landing._land(monkeypatch)
    result = queue_landing.land_once()
    assert result["landed"] == [landing.RUN], result
    assert landed == [landing.RUN]


def test_admission_passes_do_not_repeat_the_station_record(chain_repo, tmp_path):
    orphan._ended()
    orphan._refuse(chain_repo, "r-ended-review", fixture.ENDED_SESSION)
    with station_store.StationStore(tmp_path / "station") as store:
        for _ in range(2):
            _admit()
            obligations.report_unread_stopped_runs(
                store, fixture.PROJECT, now=datetime.now(UTC)
            )
        events = [
            row
            for row in store.events(audience="station")
            if row["kind"] == "obligation-set-aside"
        ]
        assert len(events) == 1, events


@pytest.mark.parametrize("action", ["adopt", "retire"])
def test_an_ended_refusal_moves_only_to_project_dispatchers(chain_repo, action):
    orphan._ended()
    orphan._refuse(chain_repo, "r-ended-review", fixture.ENDED_SESSION)
    record = lost_session_work.set_aside_work()[0]
    before = runs.read_pointer("r-ended-review")
    with pytest.raises(
        ValueError, match="ended refusals move only to project dispatchers"
    ):
        lost_session_work.answer_decision(
            record["id"],
            {"r-ended-review": {"action": action, "session": "unrelated-session"}},
        )
    assert runs.read_pointer("r-ended-review") == before
    assert {row["run_id"] for row in _aside(fixture.PROJECT)} == {"r-ended-review"}
    _no_lead(fixture.PROJECT)
