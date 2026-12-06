"""One lost session's decision failure cannot stop another request launching."""

from __future__ import annotations

# ruff: noqa: F811 - the imported fixture is also a test parameter.
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import lead_decisions, lost_session_work, queue_admission, runs
from tests.test_a_queued_run_is_admitted import (  # noqa: F401 - fixture
    PROJECT,
    SESSION,
    _config_for,
    _launcher,
    _queue,
    admit_repo,
)

UNMOUNTED_PROJECT = "unmounted-project"
FAILED_SESSION = "a-lost-session"
HEALTHY_LOST_SESSION = "b-lost-session"


def _lost_request(repository: Path, run_id: str, session: str, project: str) -> None:
    pointer = _queue(repository, node_id=run_id, run_id=run_id, session=session)
    stamp = (datetime.now(UTC) - timedelta(hours=100)).isoformat()
    pointer.update(project=project, created_at=stamp, queued_at=stamp)
    pointer["dispatch_options"]["project"] = project
    runs.queue_dispatch(pointer)


def _exercise_passes(repository: Path, *, project: str, cause: str) -> None:
    _lost_request(repository, "r-failed", FAILED_SESSION, project)
    _lost_request(repository, "r-lost-mounted", HEALTHY_LOST_SESSION, PROJECT)
    runs.queue_dispatch(_queue(repository, node_id="live", run_id="r-live"))
    _, resolve = _config_for()
    recorded: list = []

    for pass_number in range(2):
        result = queue_admission.admit_until_stopped(
            once=True,
            config_for=resolve,
            launcher=_launcher(recorded),
            lander=lambda: {"landed": []},
        )
        assert result["launched"] == (["r-live"] if pass_number == 0 else [])
        assert len(recorded) == 1
        assert runs.read_pointer("r-failed")["phase"] == "queued"
        assert not lost_session_work.decision_path(FAILED_SESSION).exists()
        decisions = lost_session_work.set_aside_work()
        assert [row["lost_session"] for row in decisions] == [HEALTHY_LOST_SESSION]
        assert decisions[0]["records"][0]["run_id"] == "r-lost-mounted"

        log = runs.crew_home() / queue_admission.ADMISSION_VERDICT_LOG
        passes = [json.loads(line) for line in log.read_text().splitlines()]
        assert len(passes) == pass_number + 1
        failures = [
            row for row in passes[-1]["pointers"] if row["run_id"] == "r-failed"
        ]
        assert len(failures) == 1
        assert failures[0]["session"] == FAILED_SESSION
        assert failures[0]["project"] == project
        assert failures[0]["verdict"] == "lost-session-decision-failed"
        assert cause in failures[0]["detail"]
        if pass_number == 0:
            assert any(
                row["run_id"] == "r-live" and row["verdict"] == "launched"
                for row in passes[-1]["pointers"]
            )


def test_an_unmounted_lost_request_is_logged_and_mounted_work_is_admitted(
    admit_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reckon.crew import lost_sessions

    monkeypatch.setattr(
        lost_sessions, "live_process_sessions", lambda sessions: {SESSION}
    )
    assert UNMOUNTED_PROJECT not in lead_decisions.mounted_project_docs()
    _exercise_passes(
        admit_repo,
        project=UNMOUNTED_PROJECT,
        cause="ValueError: project must name a mounted project",
    )


@pytest.mark.parametrize("error_type", [OSError, RuntimeError])
def test_a_decision_write_failure_is_isolated_to_its_lost_session(
    admit_repo: Path, monkeypatch: pytest.MonkeyPatch, error_type: type[Exception]
) -> None:
    from reckon.crew import lost_sessions

    monkeypatch.setattr(
        lost_sessions, "live_process_sessions", lambda sessions: {SESSION}
    )
    original = lost_session_work._write_work_record

    def failing_write(record, **kwargs):
        if record.get("lost_session") == FAILED_SESSION:
            raise error_type("decision write unavailable")
        return original(record, **kwargs)

    monkeypatch.setattr(lost_session_work, "_write_work_record", failing_write)
    _exercise_passes(
        admit_repo,
        project=PROJECT,
        cause=f"{error_type.__name__}: decision write unavailable",
    )
