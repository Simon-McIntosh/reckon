"""An unarmed project lands a reviewed run on the run's own gate.

A project whose configuration arms no suite command has no pair to measure: the
run's gate command, its log and its exit status are the whole evidence, and the
suite-delta rules that read a baseline and an after arm have nothing to protect.
Such a run lands from one completion, and its landing record says the project
arms no suite rather than recording an absent pair.

A project that arms a suite is unchanged: the same completion without suite
arms or a waiver is refused as today.
"""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon import cli as cli_module
from reckon import ledger
from reckon.crew import queue_landing, runs
from reckon.crew import review as review_module
from tests.helpers.git import git as fixture_git
from tests.helpers.landing_repository import (
    PLAN as LANDING_PLAN,
)
from tests.helpers.landing_repository import (
    PROJECT as LANDING_PROJECT,
)
from tests.helpers.landing_repository import (
    _write_origin_and_checkout,
    install_in_place_scheduler,
)

ARMED = (
    "PYTHONPATH=. .venv/bin/python -m pytest -p no:cacheprovider -q {node_test_files}"
)

GATE_COMMAND = "pytest -q tests/test_example.py"


def _delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    suite_command: str,
    declared_gate: bool = False,
    after_suite: str | None = "not armed in this run",
    gate_evidence: bool = True,
) -> dict:
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    _origin, repository = _write_origin_and_checkout(tmp_path)
    (home / "mounts.json").write_text(
        json.dumps({LANDING_PROJECT: str(repository / "docs")}), encoding="utf-8"
    )
    base = fixture_git(repository, "rev-parse", "HEAD")
    worktree = tmp_path / "worker-tree"
    fixture_git(repository, "worktree", "add", "--detach", str(worktree), "HEAD")
    (worktree / "reviewed.txt").write_text("the reviewed change\n", encoding="utf-8")
    fixture_git(worktree, "add", "reviewed.txt")
    fixture_git(
        worktree,
        "-c",
        "user.email=w@example.invalid",
        "-c",
        "user.name=W",
        "commit",
        "-q",
        "-m",
        "feat: deliver the node's change",
    )
    head = fixture_git(worktree, "rev-parse", "HEAD")
    gate_log = tmp_path / "gate.log"
    gate_log.write_text(
        f"# revision: {head}\n# command: {GATE_COMMAND}\n"
        "......\n3 passed in 0.01s\nEXIT=0\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "manifest.md"
    lines = [
        "node: implementation",
        "status: complete",
        f"commits: [{head}]",
        'changed_paths: ["reviewed.txt"]',
    ]
    if gate_evidence:
        lines += [
            f'tests: "{GATE_COMMAND}"',
            f"test_logs: [{gate_log}]",
        ]
    if after_suite is not None:
        lines.append(f"after_suite: {after_suite}")
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    run_id = "r-an-unarmed-node-lands-on-its-gate"
    pointer = {
        "run_id": run_id,
        "project": LANDING_PROJECT,
        "session": "owner",
        "repo": str(repository),
        "worktree": str(worktree),
        "process_alive": False,
        "launch": "in-harness",
        "role": "implement",
        "backend": "native",
        "created_at": "2026-12-04T09:20:00Z",
        "base_sha": base,
        "suite_command": suite_command,
        "manifest_path": str(manifest),
        "node": {
            "id": "implementation",
            "plan": LANDING_PLAN,
            "section": "s1",
            "write_paths": ["reviewed.txt"],
        },
        "gate_declaration": (
            {"command": GATE_COMMAND, "partition": ""} if declared_gate else None
        ),
    }
    runs._write_json(runs.pointer_path(run_id), pointer)
    review = review_module.parse_review(
        "\n".join(
            f"SCORE {dimension}: 20" for dimension in review_module.REVIEW_DIMENSIONS
        )
    )
    review.update(
        {
            "project": LANDING_PROJECT,
            "reviewed_run_id": run_id,
            "review_run_id": "review-of-the-unarmed-node",
            "reviewed_base_sha": base,
            "reviewed_head_sha": head,
        }
    )
    review_module.store_review(review)
    install_in_place_scheduler(monkeypatch)
    return {
        "repo": repository,
        "worktree": worktree,
        "base": base,
        "head": head,
        "run_id": run_id,
        "pointer": pointer,
        "manifest": manifest,
        "gate_log": gate_log,
    }


def _one_command(delivery: dict, *extra: str):
    return CliRunner().invoke(
        cli_module.main,
        [
            "crew",
            "complete",
            "--wait",
            "--run",
            delivery["run_id"],
            "--gate",
            "passed",
            "--commit",
            delivery["head"],
            "--outcome",
            "the reviewed change lands",
            "--checkout-path",
            str(delivery["repo"]),
            "--no-impl-change",
            "the fixture moves no plan",
            "--gate-command",
            GATE_COMMAND,
            "--gate-exit-status",
            "0",
            "--gate-log-path",
            str(delivery["gate_log"]),
            "--land",
            *extra,
        ],
    )


def _landed_record(delivery: dict) -> dict:
    path = ledger.run_path(LANDING_PROJECT, delivery["run_id"], root=delivery["repo"])
    return json.loads(path.read_text(encoding="utf-8"))


def test_an_unarmed_project_lands_from_the_one_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No waiver and no suite fields: the run's own gate lands it."""
    delivery = _delivery(tmp_path, monkeypatch, suite_command="", declared_gate=True)

    result = _one_command(delivery)

    assert result.exit_code == 0, result.output
    assert (
        fixture_git(delivery["repo"], "show", "main:reviewed.txt")
        == "the reviewed change"
    )
    assert (
        fixture_git(
            delivery["repo"], "merge-base", "--is-ancestor", delivery["head"], "main"
        )
        == ""
    )
    assert not runs.pointer_path(delivery["run_id"]).exists()
    record = _landed_record(delivery)
    assert record["suite_delta"] is None, record["suite_delta"]
    assert record["project_arms_no_suite"] is True, record


def test_the_acceptance_refusal_names_the_one_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The automatic pass cannot measure a pair, and says what to run instead."""
    delivery = _delivery(tmp_path, monkeypatch, suite_command="")

    result = queue_landing.land_once()

    assert result["landed"] == [], result
    guard = result["obligations"][0]["guard"]
    assert delivery["run_id"] in guard, guard
    advertised = re.findall(r"`([^`]+)`", guard)[-1]
    assert advertised.startswith(f"reckon crew complete --run {delivery['run_id']} "), (
        guard
    )
    assert f"--commit {delivery['head']}" in advertised, advertised
    assert "--land" in advertised, advertised
    landing = runs.read_pointer(delivery["run_id"])["admission_landing"]
    assert landing["status"] == "refused", landing
    assert fixture_git(delivery["repo"], "rev-parse", "main") != delivery["head"]

    monkeypatch.chdir(delivery["repo"])
    retry = CliRunner().invoke(cli_module.main, shlex.split(advertised)[1:])

    assert retry.exit_code == 0, retry.output
    assert (
        fixture_git(delivery["repo"], "show", "main:reviewed.txt")
        == "the reviewed change"
    )
    assert not runs.pointer_path(delivery["run_id"]).exists()


def test_an_armed_project_still_refuses_the_same_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A project that arms a suite keeps requiring its pair, as today."""
    delivery = _delivery(tmp_path, monkeypatch, suite_command=ARMED)

    result = _one_command(delivery)

    assert result.exit_code == 1, result.output
    assert "refused" in result.output, result.output
    assert "reviewed.txt" not in fixture_git(
        delivery["repo"], "ls-tree", "-r", "--name-only", "main"
    )
