"""Answering a plan review's findings queues only what may be built.

A coordinator answers the findings on a plan it has closed, and the sections
the closed plan still declares are filed, holding slots for work nobody will
build; the coordinator then has to declare a section deferred to stop it being
filed again. A closed plan declares no work whatever its sections still say, so
the one read every filing surface shares answers "closed" for it and nothing is
stored. The findings of an active plan's review are still answered into work,
and the requests the filing stores carry the same brief a whole-plan dispatch
records for the same section.

The cases drive an admission pass and a whole-plan dispatch over a synthesised
repository and crew home under ``RECKON_HOME``. Each arm gets its own home, so
two arms of one case cannot read each other's queued requests.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from reckon import crew_dispatch_commands, flight
from reckon.cli import main
from reckon.crew import plan_review, recovery, runs
from reckon.crew.admission import queueing

PROJECT = "proj"
PLAN = "plan-a"
SECTIONS = ("s1", "s2")
SESSION = "coordinator-a"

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
    "roles": {"implement": {}, "review": {"backend": "clive"}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}

#: The fields a queued request's brief is made of: what its section asks for,
#: and what the request hands its worker.
BRIEF_FIELDS = (
    "plan",
    "section",
    "goal",
    "done_when",
    "write_paths",
    "spec_level",
    "time_budget",
    "role",
    "brief",
)


def _git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments], cwd=repository, check=True, capture_output=True
    )
    return result.stdout.decode().strip()


def _section_html(name: str) -> str:
    return (
        f'<h2 id="{name}">Build {name}</h2>'
        f"<p>The {name} component does its job.</p>"
        f"<p>Write paths: <code>{name}.py</code>.</p>"
        f"<p><strong>Done when</strong> the {name} check passes.</p>"
    )


def _plan_html(status: str) -> str:
    declarations = json.dumps(dict.fromkeys(SECTIONS, "implementable")).replace(
        '"', "&quot;"
    )
    return (
        "<!doctype html>\n<html><head>\n"
        f'<meta name="docs-project" content="{PROJECT}">\n'
        '<meta name="reckon-type" content="plan">\n'
        f'<meta name="plan-slug" content="{PLAN}">\n'
        '<meta name="plan-title" content="Plan A">\n'
        f'<meta name="plan-status" content="{status}">\n'
        '<meta name="plan-version" content="3">\n'
        f'<meta name="plan-section-declarations" content="{declarations}">\n'
        "</head><body>\n"
        + "".join(_section_html(name) for name in SECTIONS)
        + "\n</body></html>\n"
    )


def _arm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, status: str
) -> tuple[Path, Path]:
    """One crew home and repository holding the plan at ``status``."""
    base = tmp_path / name
    home = base / "config"
    home.mkdir(parents=True)
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_VELOCITY_CACHE", str(home / "cache" / "velocity"))
    monkeypatch.setattr(
        flight, "resolve", lambda *args, **kwargs: SimpleNamespace(config=CONFIG)
    )
    repository = base / "checkout"
    state = repository / "docs" / "state" / PROJECT
    state.mkdir(parents=True)
    (state / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    plans = repository / "docs" / "plans"
    plans.mkdir(parents=True)
    path = plans / f"{PLAN}.html"
    path.write_text(_plan_html(status), encoding="utf-8")
    _git(repository, "init", "-q", "-b", "main")
    _git(repository, "config", "user.email", "worker@example.invalid")
    _git(repository, "config", "user.name", "Worker")
    _git(repository, "add", "--", "docs")
    _git(repository, "commit", "-q", "-m", "chore: seed the plan")
    (home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repository / "docs")}), encoding="utf-8"
    )
    queueing.forget_filled()
    return repository, path


def _findings() -> list[dict]:
    return [
        {
            "id": f"fix-{name}",
            "anchor": f"docs/plans/{PLAN}.html#{name}",
            "type": "correctness",
            "text": f"Section {name} does not say what it changes.",
        }
        for name in SECTIONS
    ]


def _store_review(path: Path) -> None:
    """Store a design review of the plan as it stands, with two findings."""
    subject = {
        "subject": "plan",
        "project": PROJECT,
        "plan_slug": PLAN,
        "plan_path": str(path.resolve()),
        "repo": str(path.parents[2]),
        "session": SESSION,
        "rubric": "design",
        "local": True,
        "run_id": "r-plan-review",
    }
    fields = recovery._review_dispatch_fields(subject)
    sidecar = json.loads(Path(fields["sidecar"]).read_text(encoding="utf-8"))
    Path(sidecar["report_path"]).write_text("RUBRIC wiring: pass\n", encoding="utf-8")
    plan_review.store_plan_review(
        {
            **sidecar,
            "findings": _findings(),
            "responses": {},
            "review_run_id": "r-plan-review",
        }
    )


def _answer_every_finding() -> list[str]:
    """Answer every finding on the plan's prepared review, returning their ids."""
    record = plan_review.read_plan_review(PROJECT, PLAN)
    assert record is not None, "the fixture stores a review before answering it"
    answered = [row["id"] for row in record.get("findings") or []]
    for finding_id in answered:
        current = plan_review.read_plan_review(PROJECT, PLAN)
        assert current is not None
        plan_review.record_response(
            current,
            finding_id,
            action="acted",
            by=SESSION,
            note="changed the plan",
        )
    stored = plan_review.read_plan_review(PROJECT, PLAN)
    assert stored is not None
    assert sorted(stored.get("responses") or {}) == sorted(answered), stored
    return answered


def _pass(repository: Path) -> dict:
    """One admission pass over the arm's project, as the service runs it."""
    return queueing.PlanQueue().fill(
        config_for=lambda _project: CONFIG,
        projects={PROJECT: repository / "docs"},
    )


def _requests() -> list[dict]:
    """The live requests of the arm's project, whatever session filed them."""
    return [
        pointer
        for pointer in runs.list_live(project=PROJECT)
        if str(pointer.get("phase") or "") in ("queued", "awaiting-upstream", "held")
    ]


def _briefs_by_section() -> dict[str, dict]:
    return {
        str((pointer.get("node") or {}).get("section") or ""): {
            field: (pointer.get("node") or {}).get(field) for field in BRIEF_FIELDS
        }
        for pointer in _requests()
    }


def _dispatch_plan(repository: Path) -> dict:
    result = CliRunner().invoke(
        main,
        [
            "crew",
            "dispatch",
            "--project",
            PROJECT,
            "--plan",
            PLAN,
            "--session",
            SESSION,
            "--repo",
            str(repository),
        ],
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


# --- cases -------------------------------------------------------------------


def test_a_closed_plans_answered_findings_queue_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A superseded plan declares no work: answering its review files nothing."""
    repository, path = _arm(tmp_path, monkeypatch, "closed", "superseded")
    _store_review(path)
    answered = _answer_every_finding()
    assert answered == [finding["id"] for finding in _findings()]

    report = _pass(repository)

    assert report["queued"] == 0, report
    assert _requests() == [], _requests()
    assert not [
        pointer
        for pointer in runs.list_live(project=PROJECT)
        if str((pointer.get("node") or {}).get("plan") or "") == PLAN
    ], runs.list_live(project=PROJECT)


def test_an_active_plans_answered_findings_carry_the_whole_plan_brief(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The requests an answer leads to brief as a whole-plan dispatch does."""
    repository, path = _arm(tmp_path, monkeypatch, "active", "active")
    _store_review(path)
    answered_ids = _answer_every_finding()
    assert answered_ids == [finding["id"] for finding in _findings()]

    report = _pass(repository)

    assert report["queued"] == len(SECTIONS), report
    answered = _briefs_by_section()
    assert sorted(answered) == sorted(SECTIONS), answered

    control_repository, _ = _arm(tmp_path, monkeypatch, "control", "active")
    monkeypatch.setattr(
        crew_dispatch_commands,
        "_dispatch_resolved_flight",
        lambda *args, **kwargs: CONFIG,
    )
    result = _dispatch_plan(control_repository)
    assert result["queued"] == len(SECTIONS), result
    dispatched = _briefs_by_section()
    assert sorted(dispatched) == sorted(SECTIONS), dispatched
    for name in SECTIONS:
        assert answered[name] == dispatched[name], (
            name,
            answered[name],
            dispatched[name],
        )
