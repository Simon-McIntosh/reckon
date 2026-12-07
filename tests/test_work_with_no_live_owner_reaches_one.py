"""A duty recorded under no live owner reaches a session that can act.

A run the admission service filed, or one a session dispatched before it ended,
is work no present session answers. When its plan has a live coordinator that
coordinator takes it; otherwise the live session of the project that dispatched
most recently does. A live owner keeps its own duty. When no session of the
project is live the duty is set aside, named on the admission pass row rather
than shown to a session that cannot act on it.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import harness_sessions, obligations, runs
from reckon.crew.dispatch_batch import ADMISSION_SERVICE_SESSION
from reckon.ledger import ledger_path

PROJECT = "no-live-owner"
PLAN_A = "plan-a"
PLAN_B = "plan-b"
PLAN_C = "plan-c"

#: The live coordinator of plan A, and the other live session of the project.
S1 = "live-s1-coordinator"
S2 = "live-s2-dispatcher"
#: A session whose harness record names a process this host cannot hold.
ENDED = "ended-session"

#: A pid no host can carry, so the harness reads its session as ended.
DEAD_PID = 2_147_483_647

ADMISSION_RUN = "r-admission-blocked-c"
ENDED_RUN_C = "r-ended-blocked-c"
ENDED_RUN_A = "r-ended-blocked-a"
S1_RUN = "r-s1-blocked-a"

NOW = datetime.now(tz=UTC)


def _git(repository: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _plan_document(slug: str) -> str:
    return (
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        '<meta name="reckon-type" content="plan">'
        f'<meta name="plan-slug" content="{slug}">'
        '<meta name="plan-status" content="active">'
        '<meta name="plan-section-declarations" content=\'{"s1": "implementable"}\'>'
        "</head><body>"
        '<h2 id="s1">Section</h2>'
        "</body></html>"
    )


@pytest.fixture()
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """A checkout, its plan documents and a mount record, in a temporary home."""
    repository = tmp_path / "repo"
    (repository / "docs" / "plans").mkdir(parents=True)
    for slug in (PLAN_A, PLAN_B, PLAN_C):
        (repository / "docs" / "plans" / f"{slug}.html").write_text(
            _plan_document(slug), encoding="utf-8"
        )
    (repository / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(repository, "init", "-q", "-b", "main")
    _git(repository, "config", "user.email", "worker@example.invalid")
    _git(repository, "config", "user.name", "Worker")
    _git(repository, "add", "seed.txt", "docs")
    _git(repository, "commit", "-q", "-m", "test: seed the ownerless-duty fixture")
    mounts = runs.crew_home() / "mounts.json"
    mounts.parent.mkdir(parents=True, exist_ok=True)
    mounts.write_text(
        json.dumps({PROJECT: str(repository / "docs")}),
        encoding="utf-8",
    )
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(mounts))
    return {"repository": repository, "mounts": mounts}


def _record_session(session: str, *, pid: int) -> None:
    directory = harness_sessions.sessions_dir()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{session}.json").write_text(
        json.dumps({"sessionId": session, "name": session, "pid": pid}),
        encoding="utf-8",
    )


def _live_sessions() -> None:
    _record_session(S1, pid=os.getpid())
    _record_session(S2, pid=os.getpid())
    _record_session(ENDED, pid=DEAD_PID)


def _ledger(rows: list[dict]) -> None:
    path = ledger_path(PROJECT)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"data": {"_version": 1, "members": [], "holds": [], "runs": rows}}),
        encoding="utf-8",
    )


def _dispatch_rows() -> None:
    """S1 coordinates plan A; S2's dispatch is the project's most recent."""
    earlier = (NOW - timedelta(minutes=30)).isoformat()
    later = (NOW - timedelta(minutes=5)).isoformat()
    _ledger(
        [
            {
                "run_id": "r-s1-dispatch",
                "project": PROJECT,
                "session": S1,
                "plan": PLAN_A,
                "dispatched_at": earlier,
            },
            {
                "run_id": "r-s2-dispatch",
                "project": PROJECT,
                "session": S2,
                "plan": PLAN_B,
                "dispatched_at": later,
            },
        ]
    )


def _blocked_pointer(
    fleet: dict[str, Path], run_id: str, *, session: str, plan: str
) -> None:
    """One live run whose manifest reports blocked, recorded under a session."""
    repository = fleet["repository"]
    manifest = repository / "manifests" / f"{run_id}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(f"node: {run_id}-node\nstatus: blocked\n", encoding="utf-8")
    runs._write_json(
        runs.pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "session": session,
            "repo": str(repository),
            "worktree": str(repository),
            "base_sha": _git(repository, "rev-parse", "HEAD"),
            "process_alive": False,
            "role": "implement",
            "manifest_path": str(manifest),
            "node": {
                "id": f"{run_id}-node",
                "plan": plan,
                "section": "s1",
                "time_budget": "20m",
                "write_paths": ["seed.txt"],
            },
        },
    )


def _blocked_runs(fleet: dict[str, Path]) -> None:
    _blocked_pointer(
        fleet, ADMISSION_RUN, session=ADMISSION_SERVICE_SESSION, plan=PLAN_C
    )
    _blocked_pointer(fleet, ENDED_RUN_C, session=ENDED, plan=PLAN_C)
    _blocked_pointer(fleet, ENDED_RUN_A, session=ENDED, plan=PLAN_A)
    _blocked_pointer(fleet, S1_RUN, session=S1, plan=PLAN_A)


def _rows(session: str) -> dict[str, dict]:
    payload = obligations.obligations(PROJECT, session)
    return {str(row.get("run_id") or ""): row for row in payload["obligations"]}


def test_a_service_run_of_an_uncoordinated_plan_reaches_the_latest_dispatcher(
    fleet: dict[str, Path],
) -> None:
    _live_sessions()
    _dispatch_rows()
    _blocked_runs(fleet)

    s1 = _rows(S1)
    s2 = _rows(S2)
    assert (ADMISSION_RUN in s1, ADMISSION_RUN in s2) == (False, True), (
        sorted(s1),
        sorted(s2),
    )
    row = s2[ADMISSION_RUN]
    assert row["kind"] == "blocked", row
    assert row["original_owner"] == ADMISSION_SERVICE_SESSION, row
    assert "the admission service" in row["reason"], row


def test_an_ended_sessions_run_of_an_uncoordinated_plan_reaches_the_latest_dispatcher(
    fleet: dict[str, Path],
) -> None:
    _live_sessions()
    _dispatch_rows()
    _blocked_runs(fleet)

    s1 = _rows(S1)
    s2 = _rows(S2)
    assert (ENDED_RUN_C in s1, ENDED_RUN_C in s2) == (False, True), (
        sorted(s1),
        sorted(s2),
    )
    row = s2[ENDED_RUN_C]
    assert row["original_owner"] == ENDED, row
    assert ENDED in row["reason"], row


def test_an_ended_sessions_run_of_a_coordinated_plan_reaches_that_coordinator(
    fleet: dict[str, Path],
) -> None:
    _live_sessions()
    _dispatch_rows()
    _blocked_runs(fleet)

    s1 = _rows(S1)
    assert ENDED_RUN_A in s1, s1.keys()
    assert s1[ENDED_RUN_A]["original_owner"] == ENDED, s1[ENDED_RUN_A]
    assert ENDED_RUN_A not in _rows(S2), _rows(S2).keys()


def test_a_live_owners_run_stays_with_its_owner(fleet: dict[str, Path]) -> None:
    _live_sessions()
    _dispatch_rows()
    _blocked_runs(fleet)

    assert S1_RUN in _rows(S1), _rows(S1).keys()
    assert S1_RUN not in _rows(S2), _rows(S2).keys()


def test_with_no_live_session_the_duty_is_set_aside_and_named(
    fleet: dict[str, Path],
) -> None:
    _live_sessions()
    _dispatch_rows()
    _blocked_runs(fleet)
    # The sessions' harness records are gone: nothing of the project is live.
    for session in (S1, S2, ENDED):
        (harness_sessions.sessions_dir() / f"{session}.json").unlink()

    assert ADMISSION_RUN not in _rows(S1), _rows(S1).keys()
    assert ADMISSION_RUN not in _rows(S2), _rows(S2).keys()

    aside = obligations.set_aside_obligations(PROJECT)
    named = {str(row["run_id"]): row for row in aside}
    assert ADMISSION_RUN in named, aside
    assert named[ADMISSION_RUN]["status"] == "set-aside", named[ADMISSION_RUN]
