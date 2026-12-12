"""A plan's queued request keeps the session coordinating the plan.

A plan whose coordinating session has stopped filing its own requests is
exactly the plan nobody's obligations cover, so the admission service must file
under that session rather than under its own name. These cases seed a ledger row
that makes a session a plan's coordinator with no live run of its own, run the
service's pass, and hold it to that session — on the first pass and on a second
one over the same plan — while a plan with no coordinator at all is still filed
under the service.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reckon import ledger
from reckon.crew import runs
from reckon.crew.admission import queueing
from reckon.crew.plan_coordinator import resolve_plan_coordinators

PROJECT = "proj"
COORDINATED = "plan-a"
UNCOORDINATED = "plan-b"
COORDINATOR = "coordinator-between-turns"
SERVICE = queueing.SERVICE_SESSION
SECTIONS = ("s1", "s2")

CONFIG = {
    "service_queues_plans": True,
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


def _git(repository: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "--no-pager", *arguments],
        cwd=repository,
        check=True,
        capture_output=True,
    )


def _plan_html_text(slug: str, sections=SECTIONS) -> str:
    declarations = json.dumps(dict.fromkeys(sections, "implementable")).replace(
        '"', "&quot;"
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
        '<meta name="plan-status" content="active">\n'
        '<meta name="plan-version" content="3">\n'
        f'<meta name="plan-section-declarations" content="{declarations}">\n'
        f"{body}\n"
    )


def _seed_checkout(root: Path, plans: dict[str, str]) -> Path:
    scripts = root / "skills" / "reckon-build" / "scripts"
    scripts.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1] / "skills" / "reckon-build" / "scripts"
    (scripts / "worktree_fleet.py").write_text(
        (source / "worktree_fleet.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    plans_dir = root / "docs" / "plans"
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    plans_dir.mkdir(parents=True, exist_ok=True)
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
        "--no-gpg-sign",
        "-q",
        "-m",
        "chore: seed checkout",
        "-m",
        "Seed the checkout the queue pass reads.",
    )
    return root


def _seed_coordinator(root: Path, plan: str, session: str) -> str:
    """A committed run row that makes ``session`` the plan's coordinator.

    No live pointer is written, so the session reads as one between turns
    rather than as a session still dispatching.
    """
    run_id = f"r-20260101T000000000000-{plan}-coordination"
    now = datetime.now(UTC).isoformat()
    (root / "docs" / "state" / PROJECT / "runs").mkdir(parents=True, exist_ok=True)
    ledger.write_run_file(
        PROJECT,
        ledger.build_record(
            run_id=run_id,
            plan=plan,
            node=f"{plan}-coordination",
            session=session,
            dispatched_at=now,
            completed_at=now,
            gate="passed",
        ),
        root=root,
    )
    return run_id


@pytest.fixture()
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    monkeypatch.setenv("RECKON_VELOCITY_CACHE", str(config_home / "cache" / "velocity"))
    root = _seed_checkout(
        tmp_path / "checkout",
        {
            COORDINATED: _plan_html_text(COORDINATED),
            UNCOORDINATED: _plan_html_text(UNCOORDINATED, sections=("s1",)),
        },
    )
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    queueing.forget_filled()
    return root


def _pass(root: Path) -> dict:
    """One service pass over the mounted project, as the service runs it."""
    return queueing.PlanQueue().fill(
        config_for=lambda _project: json.loads(json.dumps(CONFIG)),
        projects={PROJECT: root / "docs"},
    )


def _requests_for(plan: str) -> list[dict]:
    """The live requests the pass filed for one plan."""
    return [
        pointer
        for pointer in runs.list_live(project=PROJECT)
        if str(pointer.get("plan") or "") == plan
        and str(pointer.get("phase") or "") in ("queued", "awaiting-upstream", "held")
    ]


def _recorded_under(plan: str) -> set[str]:
    return {str(pointer.get("session") or "") for pointer in _requests_for(plan)}


def test_a_coordinator_between_turns_keeps_the_request(repository: Path) -> None:
    """A plan's request stays under its coordinator when that session is idle."""
    _seed_coordinator(repository, COORDINATED, COORDINATOR)

    resolved = resolve_plan_coordinators(PROJECT, root=repository)
    row = resolved["plans"][COORDINATED]
    # The precondition the case exists to test: S coordinates the plan and is
    # not live. A fixture that quietly made S live would prove nothing.
    assert row["coordinator"] == COORDINATOR, row
    assert row["live"] is False, row

    first = _pass(repository)
    assert first["queued"] >= 2, first
    assert _recorded_under(COORDINATED) == {COORDINATOR}, _requests_for(COORDINATED)

    _pass(repository)
    assert _recorded_under(COORDINATED) == {COORDINATOR}, _requests_for(COORDINATED)


def test_a_plan_with_no_coordinator_is_queued_under_the_service(
    repository: Path,
) -> None:
    """With no session coordinating it, the service files under its own name."""
    _pass(repository)
    assert _recorded_under(UNCOORDINATED) == {SERVICE}, _requests_for(UNCOORDINATED)
