"""An admission-owned refusal reaches its plan's live coordinator or the lead."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from reckon.crew import (
    harness_sessions,
    lead_decisions,
    obligation_snapshot,
    obligations,
    plan_coordinator,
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
def test_without_a_live_plan_coordinator_the_lead_gets_the_refusal_once(
    refused, ended_coordinator
):
    if ended_coordinator:
        _coordinator(SESSION, alive=False)
    _coordinator(OTHER, plan="another-plan")

    for session in (OTHER, SESSION, SERVICE_SESSION):
        assert _run_items(session) == []
    decisions = _decisions()
    assert len(decisions) == 1, decisions
    decision = decisions[0]
    assert RUN in decision["question"]
    assert "red-suite:" in decision["context"]
    assert decision["plan"] == PLAN
    assert decision["session"] != SERVICE_SESSION
    assert lead_decisions.recorded_decision(decision["id"])["held_runs"] == [RUN]
    visible = lead_decisions.read_decisions(PROJECT)["decisions"]
    assert any(row["id"] == decision["id"] for row in visible), visible
    path = lead_decisions.decision_path(decision["id"])
    before = path.stat().st_mtime_ns
    _run_items(OTHER)
    assert path.stat().st_mtime_ns == before


def test_an_unobserved_coordinator_is_not_a_live_reader(refused):
    """A plan's recorded coordinator the harness keeps no record for is not live.

    The harness not observing a session is not the same fact as observing it
    ended, but neither one is a live coordinator, so the duty falls to the
    lead's decision list rather than waiting on a session nothing carries.
    """
    _coordinator(SESSION)
    (harness_sessions.sessions_dir() / f"{SESSION}.json").unlink()

    assert _run_items(SESSION) == []
    assert _run_items(SERVICE_SESSION) == []
    decisions = _decisions()
    assert len(decisions) == 1, decisions
    assert RUN in decisions[0]["question"]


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
