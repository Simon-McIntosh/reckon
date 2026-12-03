"""Closure counts an undisposed sub-floor review row, beside unreconciled runs.

A review dimension that sits below its declared floor is a finding with its own
disposition. The obligations view reports it, but the closure drain counted only
unreconciled runs and a plan remainder, so a project could report drained while
a recorded finding still owed a repair. This module stands up one live run with
a stored review whose durability is below the floor, calls the production drain,
and asserts the count appears beside the unreconciled figure and falls to zero
once a disposition answers the dimension.

The floor is declared in the temporary host flight layer rather than written
into the record, so the verdict has to follow the configuration.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from reckon.crew import review as review_module
from reckon.crew import review_dispositions as dispositions_module
from reckon.crew import runs

PROJECT = "drain-sub-floor-fixture"
SESSION = "coordinator-fixture"
FIXTURE_PLAN = "fixture-plan"

SUB_FLOOR_SCORE = 5
DECLARED_FLOOR = 10


def _git(tree: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments], cwd=tree, check=True, capture_output=True, text=True
    )
    return completed.stdout.strip()


def _emit(scores: dict[str, int], *, base_sha: str, head_sha: str) -> str:
    lines = [f"reviewed_base_sha: {base_sha}", f"reviewed_head_sha: {head_sha}"]
    lines.extend(f"SCORE {dimension}: {score}" for dimension, score in scores.items())
    return "\n".join(lines) + "\n"


def _write_pointer(run_id: str, *, worktree: Path) -> None:
    runs._write_json(
        runs.pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "session": SESSION,
            "process_alive": False,
            "worktree": str(worktree),
            "node": {
                "id": run_id,
                "plan": FIXTURE_PLAN,
                "section": "fixture-section",
                "time_budget": "20m",
                "write_paths": ["seed.txt"],
            },
        },
    )


@pytest.fixture()
def fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    monkeypatch.delenv("RECKON_FLIGHT_CONFIG", raising=False)

    repository = tmp_path / "repo"
    (repository / "docs" / "state" / PROJECT).mkdir(parents=True)
    (repository / "seed.txt").write_text("seed\n", encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
        ("add", "seed.txt"),
        ("commit", "-q", "-m", "test: seed drain sub-floor fixture"),
    ):
        _git(repository, *arguments)
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repository / "docs")}), encoding="utf-8"
    )

    tree = tmp_path / "run-tree"
    tree.mkdir()
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
    ):
        _git(tree, *arguments)
    (tree / "work.txt").write_text("head\n", encoding="utf-8")
    _git(tree, "add", "work.txt")
    _git(tree, "commit", "-q", "-m", "test: reviewed revision")
    head_sha = _git(tree, "rev-parse", "HEAD")

    run_id = "run-sub-floor"
    _write_pointer(run_id, worktree=tree)

    record = review_module.parse_review(
        _emit(
            {
                "goal_fidelity": 19,
                "evidence": 19,
                "scope_discipline": 18,
                "durability": SUB_FLOOR_SCORE,
                "fit": 18,
                "reuse": 18,
            },
            base_sha=head_sha,
            head_sha=head_sha,
        )
    )
    record.update(
        {
            "project": PROJECT,
            "reviewed_run_id": run_id,
            "timestamp": "2026-09-28T11:00:00+00:00",
        }
    )
    review_module.store_review(record)

    (config_home / "flight.yaml").write_text(
        "gates:\n  dimension_floors:\n"
        f"    durability: {DECLARED_FLOOR}\n",
        encoding="utf-8",
    )
    return {"config_home": config_home, "run_id": run_id}


def _drain() -> dict[str, object]:
    return runs.drain(PROJECT)


def test_an_undisposed_sub_floor_row_is_counted_beside_unreconciled_runs(
    fixture: dict[str, object],
) -> None:
    report = _drain()

    assert report["undisposed_sub_floor"] == 1
    assert "unreconciled_runs" in report


def test_a_disposition_retires_the_closure_count(fixture: dict[str, object]) -> None:
    dispositions_module.record_dimension_disposition(
        PROJECT,
        str(fixture["run_id"]),
        "durability",
        kind="folded",
        node="repair-durability-node",
    )

    report = _drain()

    assert report["undisposed_sub_floor"] == 0
