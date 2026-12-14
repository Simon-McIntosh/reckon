"""A live session takes over a plan whose coordinator has ended.

A plan's coordinator is the session that dispatched its newest run, and the
ledger keeps that row after the session's process has gone. The queue read used
to treat a session holding any run pointer as still holding its plans, so a
plan whose coordinator had ended stayed answered as "coordinated by" a session
nobody could reach -- pointers in any phase, a finished one included, kept it
out of every successor's whole-plan dispatch.

Whether a session is running is one answer, read from the session-host census:
a live host's owner is a live process, and the harness record names the session
that process carries, so a session whose host has not yet been asked to follow
a project reads as running all the same. The coordinated-by answer and adoption
both read it, so the two never disagree about the same session. An id that
names no running session -- the ended session's own id included, whose harness
record still persists -- is refused, so adoption cannot be claimed for a
session that is not there.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon import ledger
from reckon.crew import dispatch_batch, lost_session_work, plan_coordinator, runs
from reckon.crew.run_paths import crew_home
from reckon.crew.runs import pointer_path

PROJECT = "proj"
SESSION = "coordinator-live"
ENDED_SESSION = "coordinator-ended"
LIVE_COORDINATOR = "coordinator-still-here"

SHARED_SPRINT = "S1"

CONFIG = {
    "default_backend": "clive",
    "local_backend": "clive",
    "backends": {
        "clive": {
            "launch": "cli",
            "command": "codex",
            "model": "local-model",
            "effort": "medium",
            "sandbox": "worktree-full",
            "time_budget": "25m",
        }
    },
    "roles": {"implement": {}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}

SECTIONS = ("s1", "s2", "s3")


def _git(repository: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "--no-pager", *arguments],
        cwd=repository,
        check=True,
        capture_output=True,
    )


def _plan_html_text(slug: str, sprint: str) -> str:
    quote = '"'
    declarations = json.dumps(dict.fromkeys(SECTIONS, "implementable")).replace(
        quote, "&quot;"
    )
    body = "".join(
        f'<h2 id="{name}">Section {name}</h2>'
        f"<p>Build {name}.</p>"
        f"<p><strong>Done when</strong> the {name} check passes.</p>"
        for name in SECTIONS
    )
    return (
        "<!doctype html>\n"
        f'<meta name="docs-project" content="{PROJECT}">\n'
        '<meta name="reckon-type" content="plan">\n'
        f'<meta name="plan-slug" content="{slug}">\n'
        f'<meta name="plan-sprint" content="{sprint}">\n'
        '<meta name="plan-status" content="active">\n'
        '<meta name="plan-version" content="3">\n'
        f'<meta name="plan-section-declarations" content="{declarations}">\n'
        f"{body}\n"
    )


def _seed_checkout(root: Path, plans: dict[str, str]) -> Path:
    """A checkout the dispatch gates accept, with the plans it is handed."""
    scripts = root / "skills" / "reckon-build" / "scripts"
    scripts.mkdir(parents=True)
    source = Path(__file__).parents[1] / "skills" / "reckon-build" / "scripts"
    (scripts / "worktree_fleet.py").write_text(
        (source / "worktree_fleet.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    plans_dir = root / "docs" / "plans"
    plans_dir.mkdir(parents=True)
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    (root / "docs" / "state" / PROJECT / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    for slug, text in plans.items():
        (plans_dir / f"{slug}.html").write_text(text, encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "worker@example.invalid")
    _git(root, "config", "user.name", "Worker")
    _git(root, "add", "--", "docs", "skills")
    _git(
        root,
        "commit",
        "-q",
        "-m",
        "chore: seed checkout",
        "-m",
        "Seed the checkout the dispatch gates read.",
    )
    return root


@pytest.fixture()
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    monkeypatch.setenv("RECKON_VELOCITY_CACHE", str(config_home / "cache" / "velocity"))
    root = _seed_checkout(
        tmp_path / "checkout",
        {
            # The plan the dispatching session already coordinates.
            "lead-plan": _plan_html_text("lead-plan", SHARED_SPRINT),
            # The ended session's plan, which the live session takes on.
            "taken-plan": _plan_html_text("taken-plan", SHARED_SPRINT),
            # A live session's plan, which it keeps.
            "live-plan": _plan_html_text("live-plan", SHARED_SPRINT),
        },
    )
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _config_for(_project: str) -> dict:
    return json.loads(json.dumps(CONFIG))


def _dispatch(repository: Path, plan: str, session: str = SESSION) -> dict:
    return dispatch_batch.queue_plan(
        PROJECT,
        plan,
        session=session,
        config_for=_config_for,
        repo_root=repository,
    )


def _seed_ledger_row(repository: Path, plan: str, session: str, *, section: str = "s9"):
    """A dispatched run whose session may have ended: its row is committed."""
    dispatched = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    run_id = f"r-{plan}-{section}-{session}".replace(" ", "-")
    ledger.run_path(PROJECT, run_id, root=repository).parent.mkdir(
        parents=True, exist_ok=True
    )
    ledger.write_run_file(
        PROJECT,
        ledger.build_record(
            run_id=run_id,
            plan=plan,
            node=f"{plan}-{section}",
            session=session,
            dispatched_at=dispatched,
            completed_at=dispatched,
            gate="passed",
        ),
        root=repository,
    )
    return run_id


def _seed_pointer(plan: str, session: str, *, section: str, phase: str) -> str:
    """A run pointer the session left behind, in the phase the case names.

    The section is deliberately one the plan does not author: the pointer is the
    ended session's held work, not a section of the plan being taken on, so it
    neither covers nor skips any authored section.
    """
    run_id = f"r-{plan}-{section}-{session}-{phase}".replace(" ", "-")
    # The ended session's work predates the successor's dispatch, which is what
    # makes the successor's rows the newest on the plan.
    now = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    pointer = {
        "run_id": run_id,
        "project": PROJECT,
        "session": session,
        "plan": plan,
        "section": section,
        "node": {"id": f"{plan}-{section}", "plan": plan, "section": section},
        "phase": phase,
        "classification": phase,
        "process_alive": phase == "working",
        "created_at": now,
        "dispatched_at": now,
        "queued_at": now,
    }
    runs._write_json(pointer_path(run_id), pointer)
    return run_id


def _ended_session_with_held_work(repository: Path) -> dict[str, str]:
    """The ended session coordinates the plan and holds two pointers.

    One pointer is working and one is complete: the reading that used to count a
    session as holding its plans regardless of whether it was still there.
    """
    _seed_ledger_row(repository, "lead-plan", SESSION)
    _seed_ledger_row(repository, "taken-plan", ENDED_SESSION)
    working = _seed_pointer("taken-plan", ENDED_SESSION, section="s8", phase="working")
    complete = _seed_pointer(
        "taken-plan", ENDED_SESSION, section="s9", phase="complete"
    )
    # The ended session's harness record outlives its process, which is exactly
    # the record a presence test must not mistake for a running session.
    _ended_harness_record(ENDED_SESSION)
    return {"working": working, "complete": complete}


def _ended_harness_record(session: str) -> None:
    """The record a session leaves behind when its harness process has gone."""
    from reckon.crew import harness_sessions

    directory = harness_sessions.sessions_dir()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"ended-{session}.json").write_text(
        json.dumps({"sessionId": session, "pid": 2147483647, "name": session}),
        encoding="utf-8",
    )


def _watch_rows() -> list[dict]:
    path = runs.watch_stream_path(PROJECT)
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_an_ended_coordinators_plan_queues_under_the_live_session(
    repository: Path,
) -> None:
    """Every implementable section queues, and the take-on row names both."""
    _ended_session_with_held_work(repository)

    result = _dispatch(repository, "taken-plan")

    assert result["queued"] == len(SECTIONS), result
    for row in result["results"]:
        assert row["status"] in ("queued", "awaiting-upstream"), row
        assert row["prior_coordinator"] == ENDED_SESSION, row

    resolution = plan_coordinator.resolve_plan_coordinators(PROJECT, root=repository)
    plan_row = (resolution.get("plans") or {}).get("taken-plan") or {}
    assert plan_row["coordinator"] == SESSION, plan_row

    rows = [row for row in _watch_rows() if row.get("plan") == "taken-plan"]
    assert len(rows) == 1, f"one take-on row, not {rows!r}"
    taken = rows[0]
    assert taken["kind"] == dispatch_batch.PLAN_TAKEN_ON_EVENT, taken
    assert taken["took_by"] == SESSION, taken
    assert taken["took_from"] == ENDED_SESSION, taken
    assert ENDED_SESSION in taken["detail"] and SESSION in taken["detail"], taken


def test_a_live_session_adopts_with_no_follower_process(
    repository: Path, a_running_session
) -> None:
    """An adopt into a running session is accepted, with no follower armed."""
    held = _ended_session_with_held_work(repository)
    record_id = _raise_set_aside(held["working"])
    # The adopter runs, and nothing carries its id: the census names the pair
    # before the host follows any project for it.
    a_running_session(SESSION)

    answered = lost_session_work.answer_decision(
        record_id, {held["working"]: {"action": "adopt", "session": SESSION}}
    )

    assert answered["adopted"] == [held["working"]], answered
    pointer = runs.read_pointer(held["working"])
    assert pointer["session"] == SESSION, pointer
    assert pointer["adopted_from"] == ENDED_SESSION, pointer


def test_adoption_under_the_ended_session_or_an_unknown_id_is_refused(
    repository: Path,
) -> None:
    """The ended session's own id and a name no record carries are both refused."""
    held = _ended_session_with_held_work(repository)
    record_id = _raise_set_aside(held["working"])
    before = runs.read_pointer(held["working"])

    for adopter in (ENDED_SESSION, "session-no-record-names"):
        with pytest.raises(ValueError, match="not running"):
            lost_session_work.answer_decision(
                record_id, {held["working"]: {"action": "adopt", "session": adopter}}
            )
        assert runs.read_pointer(held["working"]) == before, (
            "a refused adopt leaves the pointer untouched"
        )
    assert record_id in {row["id"] for row in lost_session_work.set_aside_work()}, (
        "a refused answer leaves the disposition record open"
    )


def test_a_live_coordinators_plan_keeps_answering_it_is_coordinated(
    repository: Path, a_running_session
) -> None:
    """A plan whose coordinator is running is refused, naming that session."""
    _seed_ledger_row(repository, "lead-plan", SESSION)
    _seed_ledger_row(repository, "live-plan", LIVE_COORDINATOR)
    a_running_session(LIVE_COORDINATOR)

    result = _dispatch(repository, "live-plan")

    assert result["queued"] == 0, result
    expected = f"plan coordinated by session {LIVE_COORDINATOR}"
    for row in result["results"]:
        assert row["status"] == "skipped", row
        assert row["reason"] == expected, row
        assert row["session"] == LIVE_COORDINATOR, row


def _raise_set_aside(run_id: str) -> str:
    """The disposition record the lost-session pass raises for held work."""
    record_id = lost_session_work.decision_id(ENDED_SESSION)
    path = crew_home() / "set-aside-work" / f"{record_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "id": record_id,
                "project": PROJECT,
                "session": ENDED_SESSION,
                "lost_session": ENDED_SESSION,
                "records": [
                    {"run_id": run_id, "project": PROJECT, "plan": "taken-plan"}
                ],
                "orphaned_refusals": [],
                "choice": "",
                "modified": datetime.now(UTC).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    return record_id
