"""The admission service's own session is never read as a lost coordinator.

The service files a plan's requests under its own session name when no live
coordinator owns the plan. That name belongs to no coordinator: it registers no
follower, renews no lease and runs in no process that carries it, so the
lost-session clock could only ever date it from its oldest live record. Once
that record is older than the threshold, every implement request the service
filed would be dropped from each admission pass, silently, behind a decision
asking the lead to adopt or retire work the service exists to launch.

The fixture holds one service-filed request queued 100 hours ago, past the
72-hour threshold, and one coordinator session's request of the same age with
no lease. The coordinator session must still read lost, which is the negative
control: the threshold has not been switched off. The service session must read
not lost, raise no decision, and keep its request in the queue the pass
launches from.
"""

from __future__ import annotations

import json
import os
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from reckon.crew import lost_session_work, lost_sessions
from reckon.crew.admission.queueing import SERVICE_SESSION
from reckon.crew.dispatch_batch import ADMISSION_SERVICE_SESSION
from reckon.crew.runs import _write_json, pointer_path, run_dir

PROJECT = "sample"
NOW = datetime(2026, 12, 2, 0, 0, tzinfo=UTC)
AGE = timedelta(hours=100)
COORDINATOR = "session-gone"


def _absent_pid() -> int:
    return int(Path("/proc/sys/kernel/pid_max").read_text().strip()) + 4096


def _queued(run_id: str, session: str) -> dict[str, Any]:
    moment = NOW - AGE
    directory = run_dir(run_id)
    directory.mkdir(parents=True, exist_ok=True)
    record = {
        "run_id": run_id,
        "project": PROJECT,
        "node": {"id": run_id, "plan": "plan-a", "section": "s1", "role": "implement"},
        "plan": "plan-a",
        "section": "s1",
        "session": session,
        "phase": "queued",
        "queued_at": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pid": _absent_pid(),
        "launcher_host": socket.gethostname(),
        "repo": "",
        "base_sha": "",
        "created_at": moment.timestamp(),
    }
    _write_json(pointer_path(run_id), record)
    stamp = moment.timestamp()
    for touched in (pointer_path(run_id), directory):
        os.utime(touched, (stamp, stamp))
    return record


@pytest.fixture
def queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    from reckon.crew import lead_decisions

    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "reckon-home"))
    docs = tmp_path / "docs"
    docs.mkdir()
    monkeypatch.setattr(lead_decisions, "mounted_project_docs", lambda: {PROJECT: docs})
    monkeypatch.setattr(lost_sessions, "live_process_sessions", lambda sessions: set())
    return [
        _queued("r-service-request", SERVICE_SESSION),
        _queued("r-coordinator-request", COORDINATOR),
    ]


def test_both_modules_name_the_same_service_session() -> None:
    assert SERVICE_SESSION == ADMISSION_SERVICE_SESSION


def test_the_service_session_is_not_lost_and_a_coordinator_is(queue) -> None:
    reads = lost_sessions.LostSessionReads(pointers=queue, now=NOW)
    service = reads.answer(SERVICE_SESSION, PROJECT)
    coordinator = reads.answer(COORDINATOR, PROJECT)

    assert service["lost"] is False, service
    assert service["lost_since"] is None
    assert coordinator["lost"] is True, coordinator


def test_the_service_requests_stay_in_the_launch_queue(queue) -> None:
    reads = lost_sessions.LostSessionReads(pointers=queue, now=NOW)
    answers = reads.answers([(PROJECT, SERVICE_SESSION), (PROJECT, COORDINATOR)])
    raised = lost_session_work.raise_lost_session_work(
        queue, answers=answers, moment=NOW
    )
    kept, suppressed = lost_session_work.suppress_lost_session_requests(
        queue, sessions=raised["sessions"]
    )

    assert raised["sessions"] == [COORDINATOR]
    assert not lost_session_work.decision_path(SERVICE_SESSION).exists()
    assert [row["run_id"] for row in kept] == ["r-service-request"]
    assert suppressed == ["r-coordinator-request"]


def test_a_decision_raised_for_the_service_is_closed_as_void(queue) -> None:
    """A decision a store already holds for the service stops holding its work.

    The landing pass reads open decisions from the store rather than from the
    pass's own reading, so a decision raised before the service was exempt
    would keep skipping the service's landings. The next raise closes it with
    no answer, and the coordinator's decision, raised in the same pass, stays
    open: the closing is aimed at the service's record alone.
    """
    service_row = queue[0]
    path = lost_session_work.decision_path(SERVICE_SESSION)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "id": lost_session_work.decision_id(SERVICE_SESSION),
                "lost_session": SERVICE_SESSION,
                "session": SERVICE_SESSION,
                "project": PROJECT,
                "choice": "",
                "records": [{"run_id": service_row["run_id"]}],
                "held_requests": [service_row["run_id"]],
            }
        ),
        encoding="utf-8",
    )
    assert lost_session_work.skip_lost_session_landings(service_row)

    reads = lost_sessions.LostSessionReads(pointers=queue, now=NOW)
    answers = reads.answers([(PROJECT, SERVICE_SESSION), (PROJECT, COORDINATOR)])
    raised = lost_session_work.raise_lost_session_work(
        queue, answers=answers, moment=NOW
    )

    closed = json.loads(path.read_text(encoding="utf-8"))
    assert raised["voided"] == [lost_session_work.decision_id(SERVICE_SESSION)]
    assert closed["choice"] == lost_session_work.VOID_CHOICE
    assert closed["held_requests"] == [service_row["run_id"]]
    assert lost_session_work.sessions_with_open_decision() == {COORDINATOR}
    assert lost_session_work.skip_lost_session_landings(service_row) == ""
    assert lost_session_work.skip_lost_session_landings(queue[1])
