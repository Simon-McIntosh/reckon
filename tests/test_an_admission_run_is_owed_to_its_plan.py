"""An admission-owned refusal reaches a live session or is set aside."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from reckon.crew import (
    harness_sessions,
    obligation_snapshot,
    obligations,
    plan_coordinator,
    queue_view,
    runs,
)
from reckon.crew.admission.queueing import SERVICE_SESSION
from tests import test_the_lander_leaves_a_red_run_to_its_coordinator as landing

PROJECT = landing.PROJECT
PLAN = landing.PLAN
RUN = landing.RUN
SESSION = "plan-coordinator"
OTHER = "other-plan-coordinator"
DEAD_PID = 2_147_483_647

delivery = landing.delivery


def _coordinator(session: str, *, plan: str = PLAN, alive: bool = True) -> None:
    directory = harness_sessions.sessions_dir()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{session}.json").write_text(
        json.dumps({"sessionId": session, "pid": os.getpid() if alive else DEAD_PID})
    )
    runs._write_json(
        runs.pointer_path(f"r-{session}"),
        {
            "run_id": f"r-{session}",
            "project": PROJECT,
            "session": session,
            "plan": plan,
            "node": {"id": f"coordinate-{session}", "plan": plan},
            "phase": "queued",
            "dispatched_at": (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        },
    )


@pytest.fixture()
def refused(delivery):
    pointer = runs.read_pointer(RUN)
    pointer["session"] = SERVICE_SESSION
    pointer["plan"] = PLAN
    pointer["section"] = "s1"
    runs._write_json(runs.pointer_path(RUN), pointer)
    landing._red_suite_arms(delivery)
    result = landing._refusal(delivery)
    assert result["obligations"][0]["guard"].startswith("red-suite:")
    assert runs.read_pointer(RUN)["admission_landing"]["status"] == "refused"
    return delivery


def _run_items(session: str) -> list[dict]:
    return [
        item
        for item in obligations.obligations(PROJECT, session)["obligations"]
        if item["run_id"] == RUN
    ]


def _decisions() -> list[dict]:
    return [
        record
        for path in (runs.crew_home() / "decisions").glob("*.json")
        if RUN in (record := json.loads(path.read_text())).get("held_runs", [])
        and not record.get("answered_at")
    ]


def test_a_refused_admission_run_reaches_its_live_plan_coordinator(refused):
    _coordinator(SESSION)
    _coordinator(OTHER, plan="another-plan")
    ownership = plan_coordinator.resolve_plan_coordinators(PROJECT)
    assert ownership["plans"][PLAN]["coordinator"] == SESSION

    items = _run_items(SESSION)

    assert any(item["kind"] == "landing-refused" for item in items), items
    assert any("red-suite:" in item["reason"] for item in items), items
    assert _run_items(OTHER) == []
    assert _run_items(SERVICE_SESSION) == []
    assert _decisions() == []
    assert runs.read_pointer(RUN)["session"] == SERVICE_SESSION


def test_the_published_payload_reaches_the_same_plan_coordinator(refused):
    _coordinator(SESSION)
    state = obligation_snapshot.fleet_state(PROJECT)
    payload = obligation_snapshot.payload_for(state, SESSION)
    items = [item for item in payload["obligations"] if item["run_id"] == RUN]
    assert any(item["kind"] == "landing-refused" for item in items), items
    service = obligation_snapshot.payload_for(state, SERVICE_SESSION)
    assert all(item["run_id"] != RUN for item in service["obligations"])


@pytest.mark.parametrize("ended_coordinator", [False, True])
def test_without_a_live_project_dispatcher_the_refusal_is_set_aside(
    refused, ended_coordinator
):
    if ended_coordinator:
        _coordinator(SESSION, alive=False)
    _coordinator(OTHER, plan="another-plan", alive=False)

    for session in (OTHER, SESSION, SERVICE_SESSION):
        assert _run_items(session) == []
    assert _decisions() == []
    aside = queue_view.queue_view(PROJECT)["set_aside"]
    assert [row["run_id"] for row in aside] == [RUN], aside
    assert "red-suite:" in aside[0]["reason"]
    assert aside[0]["plan"] == PLAN
    _run_items(OTHER)
    assert queue_view.queue_view(PROJECT)["set_aside"] == aside


@pytest.mark.parametrize("ended_coordinator", [False, True])
def test_a_repairable_refusal_reaches_the_latest_live_project_dispatcher(
    refused, ended_coordinator
):
    if ended_coordinator:
        _coordinator(SESSION, alive=False)
    _coordinator(OTHER, plan="another-plan")

    items = _run_items(OTHER)
    assert len(items) == 1, items
    assert items[0]["kind"] == "landing-refused"
    assert "red-suite:" in items[0]["reason"]
    assert "reckon crew resume" in items[0]["next_command"]
    pointer = runs.read_pointer(RUN)
    charge = obligations.duty_charge_reading(pointer, pointer)
    assert charge["session"] == OTHER
    assert charge["owner"] == SERVICE_SESSION
    assert charge["inherited"] is True
    assert "dispatched most recently" in charge["reason"]
    assert _run_items(SESSION) == []
    assert _run_items(SERVICE_SESSION) == []
    assert queue_view.queue_view(PROJECT)["set_aside"] == []
    assert _decisions() == []
    assert runs.read_pointer(RUN)["session"] == SERVICE_SESSION


def test_an_unobserved_coordinator_is_not_a_live_reader(refused):
    """A plan's recorded coordinator the harness keeps no record for is not live.

    The harness not observing a session is not the same fact as observing it
    ended, but neither one is a live coordinator, so the duty is set aside
    until a coordinator can act.
    """
    _coordinator(SESSION)
    (harness_sessions.sessions_dir() / f"{SESSION}.json").unlink()

    assert _run_items(SESSION) == []
    assert _run_items(SERVICE_SESSION) == []
    assert _decisions() == []
    aside = queue_view.queue_view(PROJECT)["set_aside"]
    assert [row["run_id"] for row in aside] == [RUN], aside


def test_a_human_dispatchers_refusal_keeps_its_recorded_owner(refused):
    _coordinator(OTHER)
    pointer = runs.read_pointer(RUN)
    pointer["session"] = SESSION
    runs._write_json(runs.pointer_path(RUN), pointer)
    assert any(item["kind"] == "landing-refused" for item in _run_items(SESSION))
    assert _run_items(OTHER) == []
    assert _decisions() == []


def test_a_service_request_waiting_for_admission_raises_no_lead_decision(refused):
    pointer = runs.read_pointer(RUN)
    pointer["phase"] = "queued"
    pointer.pop("admission_landing")
    runs._write_json(runs.pointer_path(RUN), pointer)
    assert _run_items(SESSION) == []
    assert _run_items(SERVICE_SESSION) == []
    assert _decisions() == []
