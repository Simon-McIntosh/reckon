"""A plan whose coordinating session has ended can be taken on by its successor.

A plan's coordinator is derived from the session that dispatched its most recent
run. That derivation names an ended session exactly as it names a live one, so
before this a plan whose coordinator had gone idle was held out of the queue for
ever: every section was skipped as coordinated by the ended session, and no verb
moved the plan. An ended coordinator holds nothing now: the plan reads as
unowned, the rule that constrains which unowned plan a session may take on
decides, and a live coordinator keeps its plan with the refusal naming it. Every
row the call prints also names the session that coordinated the plan before the
call, so a caller told to leave a plan knows which session to ask.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon import ledger
from reckon.crew import dispatch_batch, plan_coordinator, runs
from reckon.crew.runs import pointer_path

PROJECT = "proj"
SESSION = "coordinator-a"
OTHER_SESSION = "coordinator-b"
LIVE_SESSION = "coordinator-live"

#: The sprint the dispatching session's own plan sits in.
SHARED_SPRINT = "S1"
#: A sprint the dispatching session coordinates nothing in.
FOREIGN_SPRINT = "S2"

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


def _plan_html_text(slug: str, sprint: str, sections=SECTIONS) -> str:
    quote = '"'
    declarations = json.dumps(dict.fromkeys(sections, "implementable")).replace(
        quote, "&quot;"
    )
    body = "".join(
        f'<h2 id="{name}">Section {name}</h2>'
        f"<p>Build {name}.</p>"
        f"<p><strong>Done when</strong> the {name} check passes.</p>"
        for name in sections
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
            # An ended session's plan in the sprint the session works in, and
            # one in a sprint it works in nothing.
            "taken-plan": _plan_html_text("taken-plan", SHARED_SPRINT),
            "foreign-plan": _plan_html_text("foreign-plan", FOREIGN_SPRINT),
            # A live session's plan, which keeps it.
            "live-plan": _plan_html_text("live-plan", SHARED_SPRINT),
        },
    )
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _config_for(_project: str) -> dict:
    return json.loads(json.dumps(CONFIG))


def _dispatch(repository: Path, plan: str, session: str = SESSION, **kwargs) -> dict:
    return dispatch_batch.queue_plan(
        PROJECT,
        plan,
        session=session,
        config_for=_config_for,
        repo_root=repository,
        **kwargs,
    )


def _seed_ledger_row(repository: Path, plan: str, session: str) -> str:
    """A dispatched run that has ended: its row is committed, no pointer lives."""
    dispatched = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    run_id = f"r-{plan}-s1-{session}".replace(" ", "-")
    ledger.run_path(PROJECT, run_id, root=repository).parent.mkdir(
        parents=True, exist_ok=True
    )
    ledger.write_run_file(
        PROJECT,
        ledger.build_record(
            run_id=run_id,
            plan=plan,
            node=f"{plan}-s1",
            session=session,
            dispatched_at=dispatched,
            completed_at=dispatched,
            gate="passed",
        ),
        root=repository,
    )
    return run_id


def _seed_live_pointer(plan: str, session: str) -> str:
    """A dispatched run that is still dispatching, so its session reads live."""
    run_id = f"r-{plan}-s1-{session}-live".replace(" ", "-")
    now = datetime.now(UTC).isoformat()
    pointer = {
        "run_id": run_id,
        "project": PROJECT,
        "session": session,
        "plan": plan,
        "section": "s1",
        "node": {"id": f"{plan}-s1", "plan": plan, "section": "s1"},
        "phase": "running",
        "classification": "running",
        "process_alive": True,
        "created_at": now,
        "dispatched_at": now,
        "queued_at": now,
    }
    runs._write_json(pointer_path(run_id), pointer)
    return run_id


def _coordinator_of(repository: Path, plan: str) -> tuple[bool, str | None]:
    resolution = plan_coordinator.resolve_plan_coordinators(PROJECT, root=repository)
    row = (resolution.get("plans") or {}).get(plan) or {}
    return bool(row.get("tier") == "coordinator"), row.get("coordinator")


def test_a_successor_queues_an_ended_coordinators_plan(repository: Path) -> None:
    """The ended session's plan is queued, and the successor then coordinates it."""
    _seed_ledger_row(repository, "lead-plan", SESSION)
    _seed_ledger_row(repository, "taken-plan", OTHER_SESSION)

    result = _dispatch(repository, "taken-plan")

    assert result["queued"] == len(SECTIONS), result
    for row in result["results"]:
        assert row["status"] in ("queued", "awaiting-upstream"), row
        assert row["prior_coordinator"] == OTHER_SESSION, row

    tiered, coordinator = _coordinator_of(repository, "taken-plan")
    assert tiered, "the dispatch made the session the plan's coordinator"
    assert coordinator == SESSION, coordinator


def test_a_session_outside_the_sprint_cannot_take_the_plan(repository: Path) -> None:
    """An ended session's plan in a foreign sprint is refused with that reason."""
    _seed_ledger_row(repository, "lead-plan", SESSION)
    _seed_ledger_row(repository, "foreign-plan", OTHER_SESSION)

    result = _dispatch(repository, "foreign-plan")

    assert result["queued"] == 0, result
    for row in result["results"]:
        assert row["status"] == "skipped", row
        assert row["reason"] == dispatch_batch.QUEUE_ANSWER_SPRINT, row
        assert row["queue_answer"] == dispatch_batch.QUEUE_ANSWER_SPRINT, row
        assert row["prior_coordinator"] == OTHER_SESSION, row

    live = list(runs.list_live(project=PROJECT))
    assert not [
        pointer
        for pointer in live
        if str((pointer.get("node") or {}).get("plan") or "") == "foreign-plan"
    ], "a skipped plan has no request"


def test_a_live_coordinators_plan_is_refused_naming_it(
    repository: Path,
    a_running_session,
) -> None:
    """A live coordinator keeps its plan, and the refusal names it."""
    _seed_ledger_row(repository, "lead-plan", SESSION)
    _seed_live_pointer("live-plan", LIVE_SESSION)
    # A pointer says what a session dispatched, not whether it is still there:
    # the census pair is what reads the session as running.
    a_running_session(LIVE_SESSION)

    result = _dispatch(repository, "live-plan")

    assert result["queued"] == 0, result
    expected = f"plan coordinated by session {LIVE_SESSION}"
    for row in result["results"]:
        assert row["status"] == "skipped", row
        assert row["reason"] == expected, row
        assert row["session"] == LIVE_SESSION, row
        assert row["prior_coordinator"] == LIVE_SESSION, row


def test_the_dry_run_reports_the_same_rows(repository: Path) -> None:
    """The preview reports the same sections and prior coordinator, and queues none."""
    _seed_ledger_row(repository, "lead-plan", SESSION)
    _seed_ledger_row(repository, "taken-plan", OTHER_SESSION)

    preview = _dispatch(repository, "taken-plan", dry_run=True)

    assert preview["queued"] == len(SECTIONS), preview
    assert [row["section"] for row in preview["results"]] == list(SECTIONS)
    for row in preview["results"]:
        assert row["status"] == "would-queue", row
        assert row["prior_coordinator"] == OTHER_SESSION, row

    assert not [
        pointer
        for pointer in runs.list_live(project=PROJECT)
        if str((pointer.get("node") or {}).get("plan") or "") == "taken-plan"
    ], "a dry run writes no request"
