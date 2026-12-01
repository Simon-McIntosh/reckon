"""A completion request lands only the run's head as it stands when driven.

A promotion resolves the revision it asserts from the commits it is presented,
preferring them over the worktree's ``HEAD`` because a cited commit is the diff
the promotion already measured. That is right while the request names the head,
and wrong once the run's worktree has advanced: the request still names the old
commit, so the promotion and its landing carry a revision the run has since
moved past. The head that stands when the request is driven is the run's own
worktree ``HEAD``.

These cases file a landing request naming the run's head, add a commit to the
run's worktree, and drive the request through the promotion service. The
request is refused, naming both the commits it named and the head; the primary
branch carries none of it, and the section declaration is unchanged. A request
naming the new head lands it.

The declared mutation removes the head comparison: the stale request then
promotes and merges the older head, and the refusal case fails.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon import _store
from reckon import cli as cli_module
from reckon.crew import promotion_requests as requests
from reckon.crew.runs import _write_json, pointer_path
from tests.helpers.git import git as _git

RUN_ID = "r-20261130T230000000000-a-request-lands-only-the-current-head"
SECTION = "s1"

_SEED = (
    "<!doctype html><html><head>"
    '<meta name="docs-project" content="proj">'
    '<meta name="reckon-type" content="plan">'
    '<meta name="plan-slug" content="plan-a">'
    '<meta name="plan-status" content="active">'
    '<meta name="plan-section-declarations" '
    'content=\'{"s1":"implementable"}\'>'
    "<title>One call lands a run</title>"
    '</head><body><h2 id="s1">The section</h2>'
    '<section data-reckon="section" data-id="s1" data-effort-hours="1.0" '
    'data-capability-version="1.0" data-capability-class="general" '
    'data-capability-reasoning="standard" '
    'data-capability-verification="strict" '
    'data-capability-risk="elevated" data-status="implementable" '
    'data-links=""></section>'
    '<main class="plan-doc"></main></body></html>\n'
)


def _write_commit(repository: Path, name: str, text: str) -> str:
    (repository / name).write_text(text, encoding="utf-8")
    _git(repository, "add", name)
    _git(repository, "commit", "-q", "-m", f"test: {text.strip()}")
    return _git(repository, "rev-parse", "HEAD")


def _carries(repository: Path, revision_and_path: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repository), "cat-file", "-e", revision_and_path],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


@pytest.fixture()
def run(tmp_path: Path, isolated_reckon_home: Path, monkeypatch) -> dict:
    """A landing run whose worktree sits one commit above the seed."""
    monkeypatch.setenv("RECKON_HOME", str(isolated_reckon_home))
    from tests.helpers.landing_repository import _write_origin_and_checkout

    origin, repository = _write_origin_and_checkout(tmp_path)
    plan = repository / "docs" / "plans" / "plan-a.html"
    plan.write_text(_SEED, encoding="utf-8")
    _git(repository, "add", "docs/plans/plan-a.html")
    _git(repository, "commit", "-q", "-m", "test: declare the section implementable")
    _git(repository, "push", "-q", "origin", "main")
    seed = _git(repository, "rev-parse", "HEAD")
    (isolated_reckon_home / "mounts.json").write_text(
        json.dumps({"proj": str(repository / "docs")}), encoding="utf-8"
    )
    worktree = tmp_path / "tree"
    _git(repository, "worktree", "add", "--detach", str(worktree), seed)
    head = _write_commit(worktree, "reviewed.txt", "the reviewed head landed\n")
    manifest = tmp_path / "manifest.md"
    manifest.write_text("node: node-a\nstatus: complete\n", encoding="utf-8")
    gate_log = tmp_path / "gate.log"
    gate_log.write_text("# command: true\nEXIT=0\n", encoding="utf-8")
    _write_json(
        pointer_path(RUN_ID),
        {
            "run_id": RUN_ID,
            "project": "proj",
            "repo": str(repository),
            "worktree": str(worktree),
            "launch": "in-harness",
            "role": "implement",
            "member": "worker-a",
            "backend": "native",
            "created_at": "2026-11-30T23:00:00Z",
            "base_sha": seed,
            "manifest_path": str(manifest),
            "node": {
                "id": "node-a",
                "plan": "plan-a",
                "section": SECTION,
                "time_budget": "35m",
                "write_paths": ["reviewed.txt"],
            },
        },
    )
    return {
        "origin": origin,
        "repository": repository,
        "worktree": worktree,
        "run_id": RUN_ID,
        "head": head,
        "seed": seed,
        "gate_log": gate_log,
    }


def _file_landing_request(run: dict, head: str):
    """File the landing request without --wait, so it queues for the drain."""
    return CliRunner().invoke(
        cli_module.main,
        [
            "crew",
            "complete",
            "--run",
            run["run_id"],
            "--gate",
            "passed",
            "--commit",
            head,
            "--outcome",
            "one call promoted, merged, pushed and released the run",
            "--no-impl-change",
            "the fixture lands one file and moves no plan",
            "--waive-unreviewed-promotion",
            "the fixture measures the head comparison, not the review requirement",
            "--gate-command",
            "true",
            "--gate-exit-status",
            "0",
            "--gate-log-path",
            str(run["gate_log"]),
            "--land",
        ],
    )


def _drive(run_id: str) -> tuple[list[str], dict]:
    service = requests.PromotionService()
    launched = service.tick()
    service.settle(timeout=180)
    return launched, requests.read_promotion(run_id)


def test_a_request_behind_the_run_head_is_refused_naming_both(run: dict) -> None:
    filed = _file_landing_request(run, run["head"])
    assert filed.exit_code == 0, filed.output
    assert requests.read_promotion(run["run_id"])["phase"] == requests.REQUESTED

    later = _write_commit(run["worktree"], "reviewed.txt", "the repaired head\n")

    launched, receipt = _drive(run["run_id"])

    assert launched == [run["run_id"]], launched
    assert receipt["phase"] == requests.REFUSED, receipt
    assert run["head"] in receipt["error"], receipt
    assert later in receipt["error"], receipt
    # The run was not promoted: its pointer survives, so no ledger row was
    # written and no landing pass can later carry the older commit.
    assert pointer_path(run["run_id"]).exists()
    # Nothing reached the primary branch, either commit.
    assert _git(run["origin"], "rev-parse", "main") == run["seed"]
    assert not _carries(run["repository"], "main:reviewed.txt")
    # The section was the fixture's only node and its declaration is unchanged.
    state, _version = _store.read_plan("proj", "plan-a")
    assert state.get("section_declarations") == {SECTION: "implementable"}, state


def test_a_request_naming_the_new_head_lands_it(run: dict) -> None:
    filed = _file_landing_request(run, run["head"])
    assert filed.exit_code == 0, filed.output
    assert requests.read_promotion(run["run_id"])["phase"] == requests.REQUESTED

    launched, receipt = _drive(run["run_id"])

    assert launched == [run["run_id"]], launched
    assert receipt["phase"] == requests.PROMOTED, receipt
    assert _git(run["origin"], "show", "main:reviewed.txt").strip() == (
        "the reviewed head landed"
    )
