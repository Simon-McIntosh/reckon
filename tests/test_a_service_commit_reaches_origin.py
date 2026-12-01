"""A commit a reckon service makes on the primary branch reaches origin.

A promotion records what will happen to a run on the project's primary branch.
A commit written there and left unpushed is visible only to the checkout that
wrote it: every other clone, follower and producer reads the branch as it was
before, sometimes for hours, until someone pushes by hand.

These cases drive the durable promotion queue against a temporary repository
whose origin is a bare repository, so the promotion is a real pass and its
commit is the product's own. A pass must leave origin's primary branch at the
commit the promotion wrote. With the remote refusing the push, the same pass
must leave the project's obligations naming the commit and the push's error; a
later pass with the remote accepting again must publish that commit and clear
the obligation.

The repository and the crew home are the test's own, so nothing here reaches
the workstation's real checkouts or pointer directory.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from reckon.crew import obligations
from reckon.crew import promotion_requests as requests
from reckon.crew.promotion_requests import PromotionService
from reckon.crew.runs import _write_json, pointer_path
from tests.helpers.git import git as _git
from tests.helpers.landing_repository import _write_origin_and_checkout

PROJECT = "proj"
PLAN = "plan-a"
SECTION = "s2"
RUN_ID = "r-20261201T090000000000-service-commit"
SECOND_RUN_ID = "r-20261201T100000000000-service-commit-later"
REAL_LIVE = Path.home() / ".config" / "reckon" / "crew" / "live"
# The remote refuses every update while this hook is installed, and reads its
# refs normally, which is the shape of a remote that is reachable but cannot
# take a push.
REFUSING_HOOK = "#!/bin/sh\necho 'the remote refused this push' >&2\nexit 1\n"


@pytest.fixture(autouse=True)
def the_real_pointer_directory_is_not_a_fixture_target() -> None:
    for run_id in (RUN_ID, SECOND_RUN_ID):
        assert not (REAL_LIVE / f"{run_id}.json").exists()
    yield
    for run_id in (RUN_ID, SECOND_RUN_ID):
        assert not (REAL_LIVE / f"{run_id}.json").exists()


def _write_plan(repo: Path) -> None:
    plan = repo / "docs" / "plans" / f"{PLAN}.html"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        f'<meta name="plan-slug" content="{PLAN}">'
        '<meta name="plan-title" content="Plan A">'
        '<meta name="plan-status" content="active">'
        '<meta name="plan-version" content="1">'
        "</head><body>"
        f'<h2 id="{SECTION}">Section two</h2>'
        "<p>A section a run lands against.</p>"
        "</body></html>\n",
        encoding="utf-8",
    )
    _git(repo, "add", "docs/plans")
    _git(repo, "commit", "-q", "-m", "docs: seed the plan")
    _git(repo, "push", "-q", "origin", "main")


def _record_a_delivered_run(repo: Path, tmp_path: Path, run_id: str) -> str:
    """A run's delivered commit, off the branch, with its manifest written."""
    worktree = tmp_path / "worktrees" / run_id
    worktree.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-q", "--detach", str(worktree), "HEAD")
    (worktree / "delivered.txt").write_text(
        f"delivered by {run_id}\n", encoding="utf-8"
    )
    _git(worktree, "add", "delivered.txt")
    _git(worktree, "commit", "-q", "-m", "feat: deliver the run's work")
    head = _git(worktree, "rev-parse", "HEAD")
    gate_log = tmp_path / f"{run_id}-gate.log"
    gate_log.write_text("# command: true\nEXIT=0\n", encoding="utf-8")
    manifest = tmp_path / "manifests" / f"{run_id}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        "node: service-commit\n"
        "status: complete\n"
        f"commits: {head}\n"
        "changed_paths: delivered.txt\n"
        "tests: true\n"
        f"test_logs: {gate_log}\n",
        encoding="utf-8",
    )
    _write_json(
        pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "repo": str(repo),
            "worktree": str(worktree),
            "base_sha": _git(repo, "rev-parse", "HEAD"),
            "launch": "in-harness",
            "role": "implement",
            "backend": "native",
            "created_at": "2026-12-01T09:00:00Z",
            "manifest_path": str(manifest),
            "node": {
                "id": "service-commit",
                "plan": PLAN,
                "section": SECTION,
                "time_budget": "20m",
                "write_paths": ["delivered.txt"],
            },
        },
    )
    return head


@pytest.fixture()
def repository(isolated_reckon_home: Path, tmp_path: Path) -> dict[str, Any]:
    """A checkout with a bare origin and a project mount for it."""
    origin, repo = _write_origin_and_checkout(tmp_path)
    _write_plan(repo)
    (isolated_reckon_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repo / "docs")}), encoding="utf-8"
    )
    return {"origin": origin, "repo": repo, "tmp_path": tmp_path}


def _request_the_promotion(run_id: str, head: str) -> dict[str, Any]:
    return requests.request_promotion(
        run_id,
        kind="complete",
        options={
            "gate": "passed",
            "commits": [head],
            "outcome": "the run's delivered work was reviewed and promoted",
            "no_impl_change": "the plan's section is declared where the run landed",
        },
    )


def _run_one_pass() -> None:
    service = PromotionService(width=1)
    service.tick()
    service.settle(timeout=120)


def _duties(project: str = PROJECT) -> list[dict[str, Any]]:
    return obligations.obligations(project, "coordinating-session")["obligations"]


def _unpublished_duties() -> list[dict[str, Any]]:
    return [
        duty
        for duty in _duties()
        if duty.get("kind") == requests.UNPUBLISHED_COMMITS_KIND
    ]


def _local_head(repo: Path) -> str:
    return _git(repo, "rev-parse", "main")


def _origin_head(origin: Path) -> str:
    return _git(origin, "rev-parse", "main")


def _is_ancestor(repository: Path, revision: str, branch: str) -> bool:
    return (
        subprocess.run(
            [
                "git",
                "-C",
                str(repository),
                "merge-base",
                "--is-ancestor",
                revision,
                branch,
            ],
            check=False,
            capture_output=True,
        ).returncode
        == 0
    )


def _refuse_pushes(origin: Path) -> Path:
    hook = origin / "hooks" / "pre-receive"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(REFUSING_HOOK, encoding="utf-8")
    hook.chmod(0o755)
    return hook


def test_a_promotions_commit_reaches_origin(repository: dict[str, Any]) -> None:
    """The pass that made the commit leaves origin carrying it."""
    repo, origin, tmp_path = (
        repository["repo"],
        repository["origin"],
        repository["tmp_path"],
    )
    head = _record_a_delivered_run(repo, tmp_path, RUN_ID)
    base = _local_head(repo)

    _request_the_promotion(RUN_ID, head)
    _run_one_pass()

    landed = _local_head(repo)
    assert landed != base, "the promotion wrote no commit to publish"
    assert _origin_head(origin) == landed, (
        "origin did not carry the commit the promotion made"
    )
    assert _unpublished_duties() == []


def test_an_unpushed_commit_is_owed_and_a_later_pass_clears_it(
    repository: dict[str, Any],
) -> None:
    """A refused push leaves a named duty; the next accepted push clears it."""
    repo, origin, tmp_path = (
        repository["repo"],
        repository["origin"],
        repository["tmp_path"],
    )
    head = _record_a_delivered_run(repo, tmp_path, RUN_ID)
    hook = _refuse_pushes(origin)

    _request_the_promotion(RUN_ID, head)
    _run_one_pass()

    landed = _local_head(repo)
    assert not _is_ancestor(origin, landed, "main"), (
        "the remote has to be behind the promotion commit for this case"
    )
    [duty] = _unpublished_duties()
    assert landed in duty["commits"], duty
    assert "the remote refused this push" in duty["reason"], duty

    hook.unlink()
    second_head = _record_a_delivered_run(repo, tmp_path, SECOND_RUN_ID)
    _request_the_promotion(SECOND_RUN_ID, second_head)
    _run_one_pass()

    assert _origin_head(origin) == _local_head(repo), (
        "the later pass did not publish the commit an earlier pass left behind"
    )
    assert _unpublished_duties() == []
