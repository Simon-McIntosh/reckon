"""A run the admission service filed moves to its plan's coordinator.

Every duty a run raises is routed by its ``session``. A run the service filed
under its own name kept that session through delivery, so a block, a refused
landing or an owed review on it reached no one. Once the plan resolves to a
coordinator, the service's pass moves the run to that session.
"""

from __future__ import annotations

from pathlib import Path

from reckon.crew import runs
from reckon.crew.admission import queueing

SERVICE = queueing.SERVICE_SESSION


def _pointer(run_id: str, plan: str, session: str) -> dict:
    record = {
        "run_id": run_id,
        "phase": "blocked",
        "project": "adopt-fixture",
        "plan": plan,
        "session": session,
        "dispatch_options": {"session": session, "queued_by": SERVICE},
    }
    runs._write_json(runs.pointer_path(run_id), record)
    return record


def test_a_service_run_moves_to_the_plans_coordinator_and_no_other() -> None:
    live = [
        _pointer("r-owned-plan", "plan-p", SERVICE),
        _pointer("r-unowned-plan", "plan-q", SERVICE),
        _pointer("r-session-run", "plan-p", "session-b"),
    ]
    ownership = {
        "plans": {
            "plan-p": {"coordinator": "session-a"},
            "plan-q": {"coordinator": None},
        }
    }
    adopted = queueing.adopt_service_runs(live, ownership)
    assert adopted == [
        {"run_id": "r-owned-plan", "plan": "plan-p", "session": "session-a"}
    ]
    moved = runs.read_pointer("r-owned-plan")
    assert moved["session"] == "session-a"
    assert moved["dispatch_options"]["session"] == "session-a"
    assert moved["dispatch_options"]["queued_by"] == SERVICE
    assert moved["session_rehomed"]["from"] == SERVICE
    assert runs.read_pointer("r-unowned-plan")["session"] == SERVICE
    assert runs.read_pointer("r-session-run")["session"] == "session-b"


def test_the_pass_reads_a_project_for_adoption_once_per_interval(
    tmp_path: Path, monkeypatch
) -> None:
    queue = queueing.PlanQueue()
    reads: list[str] = []

    def adopt(project: str, root: Path) -> list:
        reads.append(project)
        return []

    monkeypatch.setattr(queue, "_adopt", adopt)
    now = [0.0]

    def config_for(_project: str):
        raise RuntimeError("stop after the adoption read")

    docs = tmp_path / "docs"
    docs.mkdir()
    for moment in (0.0, 10.0, queueing.ADOPTION_INTERVAL_SECONDS + 1.0):
        now[0] = moment
        queue.fill(config_for=config_for, projects={"p": docs}, clock=lambda: now[0])
    assert reads == ["p", "p"]
