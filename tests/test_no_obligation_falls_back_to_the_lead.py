"""Unaddressed refusals stay inside the system until a coordinator can act."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from reckon.crew import obligations, queue_view, runs, station_store
from tests import test_an_admission_run_is_owed_to_its_plan as admission

delivery = admission.delivery
refused = admission.refused


@pytest.fixture(params=["admission", "no-repair"])
def unaddressed(refused, request):
    pointer = runs.read_pointer(admission.RUN)
    if request.param == "no-repair":
        pointer["session"] = admission.SESSION
        pointer["admission_landing"].update(
            guard="acceptance policy requires a new decision", remedy=""
        )
        runs._write_json(runs.pointer_path(admission.RUN), pointer)
    return pointer


def test_a_refusal_is_set_aside_without_asking_the_lead(unaddressed, tmp_path):
    items = admission._run_items(admission.SESSION)
    decisions = admission._decisions()
    print(f"DECISIONS={decisions}\nOBLIGATIONS={items}")
    assert decisions == []
    assert all(item.get("decision_for") != "lead" for item in items)
    assert items == []

    parked = "r-parked-request"
    runs._write_json(
        runs.pointer_path(parked),
        {
            "run_id": parked,
            "project": admission.PROJECT,
            "session": "another-session",
            "phase": "held",
            "node": {"plan": admission.PLAN},
        },
    )
    document = queue_view.queue_view(admission.PROJECT)
    aside = document["set_aside"]
    assert [row["run_id"] for row in aside] == [admission.RUN], document
    assert unaddressed["admission_landing"]["guard"] in aside[0]["reason"]
    assert document["counts"]["set_aside"] == 1
    assert parked in {row["run_id"] for row in document["requests"]}
    assert admission.RUN not in {row["run_id"] for row in document["requests"]}

    now = datetime.now(UTC)
    with station_store.StationStore(tmp_path / "station") as store:
        obligations.report_unread_stopped_runs(store, admission.PROJECT, now=now)
        obligations.report_unread_stopped_runs(
            store, admission.PROJECT, now=now + timedelta(minutes=5)
        )
        events = [
            row
            for row in store.events(audience="station")
            if row["kind"] == "obligation-set-aside"
        ]
        assert len(events) == 1, events
        assert events[0]["run"] == admission.RUN
        assert unaddressed["admission_landing"]["guard"] in events[0]["detail"]
    assert admission._decisions() == []
    assert (
        runs.read_pointer(admission.RUN)["admission_landing"]
        == unaddressed["admission_landing"]
    )


def test_a_returning_plan_coordinator_receives_the_refusal(unaddressed):
    assert admission._run_items(admission.SERVICE_SESSION) == []
    assert admission._decisions() == []
    assert len(queue_view.queue_view(admission.PROJECT)["set_aside"]) == 1

    coordinator = "returning-coordinator"
    admission._coordinator(coordinator)
    dispatch = runs.read_pointer(f"r-{coordinator}")
    dispatch["dispatched_at"] = datetime.now(UTC).isoformat()
    runs._write_json(runs.pointer_path(f"r-{coordinator}"), dispatch)
    ownership = admission.plan_coordinator.resolve_plan_coordinators(admission.PROJECT)
    assert ownership["plans"][admission.PLAN]["coordinator"] == coordinator

    items = admission._run_items(coordinator)
    assert [item["kind"] for item in items] == ["landing-refused"], items
    if unaddressed["session"] == admission.SERVICE_SESSION:
        assert "crew resume" in items[0]["next_command"]
    else:
        assert not items[0].get("next_command")
        assert items[0]["set_aside"] is True
    assert admission._run_items(admission.SESSION) == []
    assert queue_view.queue_view(admission.PROJECT)["set_aside"] == []
    assert admission._decisions() == []


def test_a_repaired_refusal_leaves_the_set_aside_view(unaddressed):
    assert admission._decisions() == []
    assert len(queue_view.queue_view(admission.PROJECT)["set_aside"]) == 1
    pointer = runs.read_pointer(admission.RUN)
    pointer.pop("admission_landing")
    pointer["phase"] = "queued"
    runs._write_json(runs.pointer_path(admission.RUN), pointer)
    assert queue_view.queue_view(admission.PROJECT)["set_aside"] == []
