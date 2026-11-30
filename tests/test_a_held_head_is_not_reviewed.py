"""A run its coordinator is holding is not reviewed until the hold is released.

A coordinator holds a delivered run when it means to carry a correction before
the run lands. The review reflex used to compose a review of the held head
anyway, so every correction cost two reviews: one of the head being corrected
and one of the corrected head. pulsed-busbar measured this on four sections on
29-30 November.

These cases drive the reflex against one real git history and an isolated crew
home:

* a delivered run its coordinator has held composes no review, and no worktree
  is ever asked for;
* after a correction is committed and the hold released, exactly one review is
  composed, and it is keyed to the corrected head rather than the head the hold
  was taken against.

The negative control removes the hold from the run and shows the reflex
composing a review of the held head, so the first case is the guard's doing and
not something else in the prompt.
"""

from __future__ import annotations

import importlib
import os
import subprocess
from pathlib import Path

import pytest

from reckon.crew import recovery, resume, runs
from reckon.crew import review as review_module

dispatch_module = importlib.import_module("reckon.crew.dispatch")

PROJECT = "held-head-review-fixture"
SESSION = "coordinator-fixture"

LOCAL_BACKEND = "clive"
OTHER_BACKEND = "delta"


def _backend(command: str) -> dict:
    return {
        "launch": "cli",
        "command": command,
        "model": "some-model",
        "effort": "high",
        "sandbox": "worktree-full",
        "session_reuse": True,
        "time_budget": "25m",
    }


CONFIG = {
    "default_backend": LOCAL_BACKEND,
    "local_backend": LOCAL_BACKEND,
    "backends": {
        LOCAL_BACKEND: _backend("codex"),
        OTHER_BACKEND: _backend("claude"),
    },
    "roles": {"implement": {}, "review": {}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}


def _git(repository: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=repository,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def _commit(repository: Path, paths: dict[str, str], message: str) -> str:
    for name, body in paths.items():
        target = repository / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    subprocess.run(
        ["git", "add", *paths], cwd=repository, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", message],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    return _git(repository, "rev-parse", "HEAD")


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A repository, an isolated crew home and a delivered implement run."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    repo = tmp_path / "repo"
    repo.mkdir()
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
    ):
        _git(repo, *arguments)
    _commit(repo, {"seed.txt": "seed\n"}, "chore: seed")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    delivered = _commit(
        repo,
        {
            "pkg/mod.py": "VALUE = 1\n",
            "docs/plans/fixture-plan.html": (
                '<meta name="docs-project" content="' + PROJECT + '">'
                '<meta name="reckon-type" content="plan">'
                '<meta name="plan-slug" content="fixture-plan">'
                '<h2 id="s2">A held head is not reviewed</h2>'
            ),
        },
        "feat: the delivered change",
    )
    (config_home / "mounts.json").write_text(
        '{"' + PROJECT + '": "' + str(repo / "docs") + '"}'
    )
    monkeypatch.setattr(
        review_module,
        "review_store_root",
        lambda base_dir=None: config_home / "reviews",
    )
    return {
        "tmp": tmp_path,
        "config_home": config_home,
        "repo": repo,
        "delivered": delivered,
    }


def _write_run(world: dict, *, run_id: str, head: str) -> dict:
    """One complete, unpromoted implement run whose worktree is the repo."""
    repo = world["repo"]
    manifest = world["config_home"] / "manifests" / f"{run_id}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        f"node: {run_id}\nstatus: complete\ncommits: [{head}]\n", encoding="utf-8"
    )
    pointer = {
        "run_id": run_id,
        "project": PROJECT,
        "session": SESSION,
        "repo": str(repo),
        "worktree": str(repo),
        "process_alive": False,
        "launch": "in-harness",
        "role": "implement",
        "manifest_path": str(manifest),
        "node": {
            "id": run_id,
            "plan": "fixture-plan",
            "write_paths": ["pkg/mod.py"],
        },
    }
    runs._write_json(runs.pointer_path(run_id), pointer)
    return pointer


def _drive_reflex(
    world: dict,
    *,
    monkeypatch: pytest.MonkeyPatch,
    created: list,
) -> dict:
    """Run the reflex for one run, recording every worktree it asks for."""
    repo = world["repo"]
    worktrees = world["tmp"] / "worktrees"

    def prepare(_repo, session, worker, base):
        path = worktrees / str(session) / str(worker)
        path.mkdir(parents=True, exist_ok=True)
        created.append({"worker": worker, "path": str(path), "base": base})
        return {
            "path": str(path),
            "base": base,
            "base_sha": _git(repo, "rev-parse", "HEAD"),
        }

    monkeypatch.setattr(dispatch_module, "_create_worktree", prepare)
    from reckon.crew.recovery_review_dispatch import dispatch_review_for_run

    record = runs.read_pointer(str(world["run_id"]))
    try:
        with runs.follower_claim(PROJECT, SESSION, delivery="stream"):
            return dispatch_review_for_run(
                record, config=CONFIG, launcher=lambda *a, **extra: os.getpid()
            )
    finally:
        from reckon import crew

        if crew.watch_state(PROJECT)["watcher_live"]:
            recovery.unwatch(PROJECT)


def test_a_held_run_composes_no_review_then_reviews_the_corrected_head_once(
    world: dict, monkeypatch: pytest.MonkeyPatch
):
    """A hold defers the review; releasing it reviews the corrected head once.

    The run is delivered at head A and its coordinator holds it. The reflex
    composes nothing and asks for no worktree. A correction is then committed
    as head B, the hold released, and the reflex composes exactly one review,
    keyed to B rather than to the held head A.
    """
    run_id = "r-held-head"
    world["run_id"] = run_id
    delivered = world["delivered"]
    _write_run(world, run_id=run_id, head=delivered)
    resume.hold_delivery(run_id, "correcting the delivered head before it lands")

    created: list = []
    held_report = _drive_reflex(world, monkeypatch=monkeypatch, created=created)

    assert held_report["dispatched"] is False, held_report
    assert held_report.get("held") is True, held_report
    assert "held by" in held_report["reason"]
    assert created == []  # no worktree was ever asked for
    assert runs.read_pointer(run_id)["review_dispatch"]["status"] == "held"

    corrected = _commit(world["repo"], {"pkg/mod.py": "VALUE = 2\n"}, "fix: correct")
    resume.release_hold(run_id, "the correction is committed")

    review_report = _drive_reflex(world, monkeypatch=monkeypatch, created=created)

    assert review_report["dispatched"] is True, review_report.get("reason")
    assert len(created) == 1  # exactly one review was composed
    recorded = runs.read_pointer(run_id)["review_dispatch"]
    assert recovery.same_revision(str(recorded["head"]), corrected)
    assert not recovery.same_revision(str(recorded["head"]), delivered)


def test_the_reflex_reviews_a_held_head_when_the_hold_is_absent(
    world: dict, monkeypatch: pytest.MonkeyPatch
):
    """Negative control: with no hold the reflex reviews the delivered head.

    This is the behaviour the guard replaces — a delivered run, no hold, and
    the reflex composes a review of the head it delivered.
    """
    run_id = "r-unheld-head"
    world["run_id"] = run_id
    _write_run(world, run_id=run_id, head=world["delivered"])

    created: list = []
    report = _drive_reflex(world, monkeypatch=monkeypatch, created=created)

    assert report["dispatched"] is True, report.get("reason")
    assert len(created) == 1
