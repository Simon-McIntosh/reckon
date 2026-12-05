"""A hand merge is recorded on the suite arms the run completed.

A reviewed head can reach the primary branch through a hand merge before a
promotion merges it. Recording that merge with no gate cited falls back to the
arms the run itself recorded: a run whose base and head arms both completed is
judged on their suite delta, and lands when its head adds no failure against
the base. A run whose head arm adds a failure is refused with the added id
named, and a run whose arms never both completed is refused as any other
uncounted-arm promotion is.

The fallback was opened without a case covering it, so a regression that refused
or misread such a recording would leave every other case green. These cases
drive it end to end through ``crew record-merge``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon import ledger
from reckon.cli import main as cli_main
from reckon.crew import review as review_module
from reckon.crew.runs import _write_json, pointer_path
from tests.helpers.git import git as _git
from tests.helpers.landing_repository import (
    PLAN,
    PROJECT,
    _write_origin_and_checkout,
)
from tests.helpers.review import with_positive_control

ARMED_COMMAND = "pytest -q tests/"


def _completed_arm(revision: str, failure_ids: list[str]) -> dict:
    """An arm that reached a pytest summary, carrying the ids it failed."""
    return {
        "revision": revision,
        "command": ARMED_COMMAND,
        "exit_status": 1 if failure_ids else 0,
        "log_path": f"/durable/{revision}.log",
        "completed": True,
        "failure_count": 1 if failure_ids else 0,
        "failure_ids": list(failure_ids),
    }


def _aborted_arm(revision: str) -> dict:
    """An arm whose program aborted before a summary was printed."""
    return {
        "revision": revision,
        "command": ARMED_COMMAND,
        "exit_status": 134,
        "log_path": f"/durable/{revision}.log",
        "completed": False,
        "failure_count": None,
        "failure_ids": [],
        "log_digest": "",
    }


def _manifest_text(head: str, arm_log: Path, baseline: dict, after: dict) -> str:
    return (
        "node: node-a\n"
        "status: complete\n"
        f"commits: {head}\n"
        f"tests: {ARMED_COMMAND}\n"
        f"test_logs: {arm_log}\n"
        f"baseline_suite: {json.dumps(baseline)}\n"
        f"after_suite: {json.dumps(after)}\n"
    )


def _pointer_record(run_id, repository, worktree, manifest, base) -> dict:
    return {
        "run_id": run_id,
        "project": PROJECT,
        "repo": str(repository),
        "worktree": str(worktree),
        "launch": "in-harness",
        "role": "implement",
        "member": "worker-a",
        "created_at": "2026-11-15T10:00:00Z",
        "backend": "native",
        "base_sha": base,
        "manifest_path": str(manifest),
        "suite_command": ARMED_COMMAND,
        "node": {
            "id": "node-a",
            "plan": PLAN,
            "section": "§4",
            "time_budget": "35m",
            "write_paths": ["reviewed.txt"],
        },
    }


def _stored_review(run_id: str) -> None:
    emitted = with_positive_control(
        "\n".join(
            f"SCORE {dimension}: 20" for dimension in review_module.REVIEW_DIMENSIONS
        )
    )
    record = review_module.parse_review(emitted)
    record.update(
        {
            "project": PROJECT,
            "reviewed_run_id": run_id,
            "review_run_id": f"review-of-{run_id}",
        }
    )
    review_module.store_review(record)


def _make_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    baseline_failures: list[str],
    after_failures: list[str],
    arms_completed: bool = True,
) -> dict:
    """A reviewed, hand-merged run whose manifest records a base/head arm pair."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    origin, repository = _write_origin_and_checkout(tmp_path)
    (tmp_path / "config" / "mounts.json").write_text(
        json.dumps({PROJECT: str(repository / "docs")}), encoding="utf-8"
    )
    run_id = "r-20261115T100000000000-a-hand-merged-run"
    worktree = tmp_path / "worktrees" / "hand-merged"
    worktree.parent.mkdir(parents=True, exist_ok=True)
    _git(repository, "worktree", "add", "--detach", str(worktree), "HEAD")
    (worktree / "reviewed.txt").write_text("the reviewed change\n", encoding="utf-8")
    _git(worktree, "add", "reviewed.txt")
    _git(worktree, "commit", "-q", "-m", "add the reviewed change")
    head = _git(worktree, "rev-parse", "HEAD")
    base = _git(repository, "rev-parse", "HEAD")
    if arms_completed:
        baseline = _completed_arm(base, baseline_failures)
        after = _completed_arm(head, after_failures)
    else:
        baseline = _aborted_arm(base)
        after = _aborted_arm(head)
    manifest = tmp_path / "manifests" / f"{run_id}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    arm_log = tmp_path / "arm.log"
    arm_log.write_text("# command: pytest\n2 passed\n", encoding="utf-8")
    manifest.write_text(
        _manifest_text(head, arm_log, baseline, after), encoding="utf-8"
    )
    _write_json(
        pointer_path(run_id),
        _pointer_record(run_id, repository, worktree, manifest, base),
    )
    _stored_review(run_id)
    return {
        "origin": origin,
        "repository": repository,
        "worktree": worktree,
        "run_id": run_id,
        "head": head,
        "base": base,
        "manifest": manifest,
    }


def _merge_head(run: dict) -> str:
    _git(
        run["repository"],
        "merge",
        "--no-ff",
        "--no-edit",
        "-m",
        "merge the reviewed change",
        run["head"],
    )
    merge_sha = _git(run["repository"], "rev-parse", "HEAD")
    _git(run["repository"], "push", "-q", "origin", "main")
    return merge_sha


def _record_merge(run: dict, merge_sha: str):
    return CliRunner().invoke(
        cli_main,
        [
            "crew",
            "record-merge",
            "--run",
            run["run_id"],
            "--merge",
            merge_sha,
            "--reason",
            "the lead merged the reviewed head by hand",
            "--checkout-path",
            str(run["repository"]),
            "--no-impl-change",
            "the fixture lands one file and moves no plan",
        ],
    )


def _row(run: dict) -> dict:
    return json.loads(
        ledger.run_path(PROJECT, run["run_id"], root=run["repository"]).read_text()
    )


def test_a_run_with_completed_arms_is_recorded_on_that_delta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both arms completed with no added failure: the run lands on its delta."""
    run = _make_run(tmp_path, monkeypatch, baseline_failures=[], after_failures=[])
    merge_sha = _merge_head(run)

    result = _record_merge(run, merge_sha)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["recorded_merge"] == merge_sha
    row = _row(run)
    assert run["head"] in row["commits"]
    delta = row["suite_delta"]
    assert delta["status"] == "clean", delta
    assert delta["added_failure_ids"] == [], delta
    assert delta["baseline_suite"]["revision"] == run["base"], delta
    assert delta["after_suite"]["revision"] == run["head"], delta
    assert not pointer_path(run["run_id"]).exists()


def test_a_run_whose_head_arm_adds_a_failure_is_refused_naming_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A head arm that adds a failure refuses the recording and names the id."""
    added = "tests/test_something.py::test_it_broke"
    run = _make_run(
        tmp_path,
        monkeypatch,
        baseline_failures=[],
        after_failures=[added],
    )
    merge_sha = _merge_head(run)

    result = _record_merge(run, merge_sha)

    assert result.exit_code != 0, result.output
    assert added in result.output, result.output
    assert pointer_path(run["run_id"]).exists()


def test_a_run_whose_arms_did_not_both_complete_is_refused_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An arm that never reached a summary is refused as any uncounted arm is."""
    run = _make_run(
        tmp_path,
        monkeypatch,
        baseline_failures=[],
        after_failures=[],
        arms_completed=False,
    )
    merge_sha = _merge_head(run)

    result = _record_merge(run, merge_sha)

    assert result.exit_code != 0, result.output
    assert "--waive-suite-delta" in result.output, result.output
    assert pointer_path(run["run_id"]).exists()
