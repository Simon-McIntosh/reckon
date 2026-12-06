"""A scored dimension names the actor a repair routes to.

The reviewer records the owning actor beside each score, because it sees the
evidence when it scores and a stored answer routes a repair without every
reader guessing. A reader may override the same dimension with a reason, and
the override is kept beside the reviewer's entry so the reviewer's answer
survives it. A dimension the reviewer left unowned records no owner rather than
a defaulted one, and an actor outside the declared vocabulary is ignored.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from reckon.crew import review as review_module
from reckon.crew import review_dispositions, runs

PROJECT = "dimension-owner-fixture"
SESSION = "coordinator-fixture"
FIXTURE_PLAN = "fixture-plan"


def _git(tree: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments], cwd=tree, check=True, capture_output=True, text=True
    )
    return completed.stdout.strip()


def _emit(*, owners: dict[str, str], base_sha: str, head_sha: str) -> str:
    scores = {
        "goal_fidelity": 18,
        "evidence": 18,
        "scope_discipline": 18,
        "durability": 18,
        "fit": 18,
        "reuse": 18,
    }
    lines = [f"reviewed_base_sha: {base_sha}", f"reviewed_head_sha: {head_sha}"]
    for dimension, score in scores.items():
        lines.append(f"SCORE {dimension}: {score}")
        lines.append(f"JUSTIFICATION {dimension}: reckon/crew/review.py:1 fixture.")
        if dimension in owners:
            lines.append(f"OWNER {dimension}: {owners[dimension]}")
    return "\n".join(lines) + "\n"


def test_parse_review_records_the_actor_each_owned_dimension_names() -> None:
    record = review_module.parse_review(
        _emit(
            owners={"durability": "worker", "fit": "tooling"},
            base_sha="a" * 40,
            head_sha="b" * 40,
        )
    )

    assert record["dimension_owners"] == {
        "durability": "worker",
        "fit": "tooling",
    }


def test_a_dimension_with_no_owner_line_records_no_owner() -> None:
    record = review_module.parse_review(
        _emit(owners={"durability": "worker"}, base_sha="a" * 40, head_sha="b" * 40)
    )

    assert "evidence" not in record.get("dimension_owners", {})
    assert review_module.dimension_owner(record, "evidence") is None


def test_an_actor_outside_the_vocabulary_is_ignored() -> None:
    record = review_module.parse_review(
        _emit(
            owners={"durability": "nobody", "fit": "worker"},
            base_sha="a" * 40,
            head_sha="b" * 40,
        )
    )

    assert "durability" not in record.get("dimension_owners", {})
    assert record["dimension_owners"]["fit"] == "worker"


def test_the_resolver_reads_the_reviewers_owner_entry() -> None:
    record = review_module.parse_review(
        _emit(owners={"reuse": "coordinator"}, base_sha="a" * 40, head_sha="b" * 40)
    )

    assert review_module.dimension_owner(record, "reuse") == "coordinator"
    assert review_module.dimension_owner(record, "reuse".upper()) == "coordinator"


def test_an_override_with_its_reason_wins_over_the_reviewer_entry() -> None:
    record = {"dimension_owners": {"durability": "worker"}}
    record["dimension_owner_overrides"] = {
        "durability": {"actor": "tooling", "reason": "the guard never ran"}
    }

    assert review_module.dimension_owner(record, "durability") == "tooling"


def test_an_override_with_no_reason_does_not_answer_the_dimension() -> None:
    record = {"dimension_owners": {"durability": "worker"}}
    record["dimension_owner_overrides"] = {
        "durability": {"actor": "tooling", "reason": "   "}
    }

    assert review_module.dimension_owner(record, "durability") == "worker"
    assert not review_module.dimension_owner_override_valid(
        {"actor": "tooling", "reason": ""}
    )


def test_the_override_writer_refuses_a_missing_reason() -> None:
    with pytest.raises(ValueError, match="must record its reason"):
        review_dispositions.record_dimension_owner_override(
            PROJECT,
            "run-not-stored",
            "durability",
            actor="tooling",
            reason="",
        )


def test_the_override_writer_refuses_an_unknown_actor() -> None:
    with pytest.raises(ValueError, match="unknown owning actor"):
        review_dispositions.record_dimension_owner_override(
            PROJECT,
            "run-not-stored",
            "durability",
            actor="nobody",
            reason="a reason",
        )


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
def stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    monkeypatch.delenv("RECKON_FLIGHT_CONFIG", raising=False)

    repository = tmp_path / "repo"
    (repository / "docs" / "state" / "fixture-plan-dir" / PROJECT).mkdir(parents=True)
    (repository / "seed.txt").write_text("seed\n", encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
        ("add", "seed.txt"),
        ("commit", "-q", "-m", "test: seed dimension owner fixture"),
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

    run_id = "run-owner"
    _write_pointer(run_id, worktree=tree)

    record = review_module.parse_review(
        _emit(
            owners={"durability": "worker"},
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
    return {"config_home": config_home, "run_id": run_id}


def test_the_override_is_stored_beside_the_reviewers_entry(
    stored: dict[str, object],
) -> None:
    dimensions = review_dispositions
    dimensions.record_dimension_owner_override(
        PROJECT,
        str(stored["run_id"]),
        "durability",
        actor="tooling",
        reason="the durability guard never runs",
    )

    _path, record = review_module.stored_record(PROJECT, str(stored["run_id"]))

    assert record["dimension_owners"]["durability"] == "worker"
    assert record["dimension_owner_overrides"]["durability"] == {
        "actor": "tooling",
        "reason": "the durability guard never runs",
    }
    assert review_module.dimension_owner(record, "durability") == "tooling"
