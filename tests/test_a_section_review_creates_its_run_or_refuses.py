"""A section review either creates its run or reports a refusal.

On 30 November a coordinator ran ``crew review --plan X --section sN`` on a
delivered plan and was told a review run had been created, naming its id, while
nothing was written: no run directory, no live pointer, no composed report.
Every read the answer invited led to an id that existed nowhere, so a
coordinator could not tell a review that failed to launch from one still
coming.

The answer is composed before anything reads it, and that is where the two
states are confused: the composition reports the id of the run it meant to
launch, and the command emitted that id whether or not a launch wrote it. The
failure behind the report is a launch that refuses after dispatch has
announced the run -- here the worktree cannot be created, which is what a base
revision git cannot check out presents as -- and the launch's unwind then
writes nothing at all, as it should. The defect was that the answer still
named a run.

So the command now resolves every id it is about to report against the disk it
wrote: the run a caller is handed to complete must have both its live pointer
and its run directory, and the composition named beside it must have its
report directory. An answer that fails the check is replaced by the refusal it
is, naming what was missing, so a caller never receives an id that names
nothing.
"""

from __future__ import annotations

import importlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from reckon import cli, flight
from reckon.crew import plan_review as plan_review_module
from reckon.crew import recovery, runs
from reckon.crew.node import CrewError

dispatch_module = importlib.import_module("reckon.crew.dispatch")

PROJECT = "sample"
PLAN_SLUG = "fixture"
UNLAUNCHABLE_SLUG = "unlaunchable"
SECTION = "s2"

CONFIG = {
    "default_backend": "worker",
    "local_backend": "worker",
    "backends": {
        "worker": {
            "launch": "in-harness",
            "model": "test-model",
            "effort": "high",
            "sandbox": "worktree-full",
            "time_budget": "20m",
        }
    },
    "roles": {
        "implement": {},
        "review": {"backend": "worker", "execution_capable": True},
    },
    "fences": {"time_budget": "20m", "needs_help_after_failures": 2},
}


def _document(slug: str) -> str:
    return (
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        '<meta name="reckon-type" content="plan">'
        f'<meta name="plan-slug" content="{slug}">'
        f'<meta name="plan-title" content="{slug}">'
        '<meta name="plan-status" content="active">'
        '<meta name="plan-version" content="1">'
        "</head><body>"
        '<h2 id="delivery">Delivery</h2>'
        "<p>Extend the existing mechanism.</p>"
        '<h2 id="s2">Second section</h2>'
        "<p>The scope a section review reads.</p>"
        "</body></html>"
    )


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "config"
    repo = tmp_path / "repo"
    home.mkdir()
    plans = repo / "docs" / "plans"
    plans.mkdir(parents=True)
    monkeypatch.setenv("RECKON_HOME", str(home))
    for slug in (PLAN_SLUG, UNLAUNCHABLE_SLUG):
        (plans / f"{slug}.html").write_text(_document(slug), encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "test@example.invalid"),
        ("config", "user.name", "Test"),
        ("add", "docs"),
        ("commit", "-q", "-m", "chore: seed plans", "-m", "Supply plans."),
    ):
        subprocess.run(["git", *arguments], cwd=repo, check=True, capture_output=True)
    (home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repo / "docs")}), encoding="utf-8"
    )
    monkeypatch.setattr(
        flight, "resolve", lambda **kwargs: SimpleNamespace(config=CONFIG)
    )
    return home, repo


def _review(slug: str):
    return CliRunner().invoke(
        cli.main,
        [
            "crew",
            "review",
            "--project",
            "sample",
            "--plan",
            slug,
            "--session",
            "coordinator",
            "--section",
            "s2",
        ],
    )


def _prepare_worktree(tmp_path: Path, repo: Path):
    """The worktree dispatch cuts, created for real so the launch completes.

    The directory is the only part of a worktree these cases need: nothing is
    spawned, because the configured lane launches in harness, and the run's
    pointer and run directory are written whether or not a worker runs. So the
    answered review proves what the answer names without needing a worker.
    """
    head = subprocess.run(
        [
            "git",
            "rev-parse",
            "HEAD",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    def prepare(*_args):
        path = tmp_path / "worktree"
        path.mkdir(parents=True, exist_ok=True)
        return {"path": str(path), "base": "HEAD", "base_sha": head}

    return prepare


def _written_reviews() -> tuple[list[str], list[str], list[str]]:
    """Every trace a review leaves: live pointers, run directories, reports."""
    pointers = sorted(
        str(pointer.get("run_id") or "") for pointer in runs.list_live(project="sample")
    )
    run_root = runs.runs_dir()
    directories = (
        sorted(path.name for path in run_root.iterdir() if path.is_dir())
        if run_root.is_dir()
        else []
    )
    root = plan_review_module.review_report_directory(
        "sample", "fixture", "unused"
    ).parent
    reports = sorted(path.name for path in root.iterdir()) if root.is_dir() else []
    return pointers, directories, reports


def test_a_section_review_that_launches_answers_with_a_run_on_disk(
    project, monkeypatch, tmp_path
) -> None:
    _home, repo = project
    monkeypatch.setattr(
        dispatch_module, "_create_worktree", _prepare_worktree(tmp_path, repo)
    )

    result = _review("fixture")

    assert result.exit_code == 0, result.output
    answer = json.loads(result.stdout)
    assert answer["run_id"] != answer["reviewed_run_id"], answer
    assert runs.pointer_path(answer["run_id"]).is_file(), answer
    assert runs.run_dir(answer["run_id"]).is_dir(), answer
    report_dir = plan_review_module.review_report_directory(
        "sample", "fixture", answer["reviewed_run_id"]
    )
    assert report_dir.is_dir(), answer


def test_a_review_whose_launch_creates_nothing_is_refused(project, monkeypatch) -> None:
    def refuse(*_args):
        raise CrewError(
            "worktree creation failed: the base revision is not in the repository"
        )

    monkeypatch.setattr(dispatch_module, "_create_worktree", refuse)
    monkeypatch.setattr(
        flight, "resolve", lambda **kwargs: SimpleNamespace(config=CONFIG)
    )
    before = _written_reviews()

    result = _review("unlaunchable")

    assert result.exit_code != 0, result.output
    answer = json.loads(result.stdout)
    assert answer["refused"] is True, answer
    assert "run_id" not in answer, answer
    assert "reviewed_run_id" not in answer, answer
    assert "no live pointer" in answer["reason"], answer
    assert _written_reviews() == before, answer


def test_an_answer_naming_a_run_it_never_created_is_refused(
    project, monkeypatch
) -> None:
    subject = {"project": "sample", "plan_slug": "fixture", "session": "coordinator"}
    monkeypatch.setattr(recovery, "plan_review_subject", lambda *a, **k: dict(subject))
    monkeypatch.setattr(
        recovery,
        "dispatch_review_for_run",
        lambda *a, **k: {
            "run_id": "r-20261130T043411099989-plan-review-of-fixture",
            "dispatched": False,
            "reason": "the review cannot be composed against this plan",
        },
    )
    before = _written_reviews()

    result = _review("fixture")

    assert result.exit_code != 0, result.output
    answer = json.loads(result.stdout)
    assert answer["refused"] is True, answer
    assert "run_id" not in answer, answer
    assert "no live pointer" in answer["reason"], answer
    assert _written_reviews() == before, answer
