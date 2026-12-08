"""A review run that stored no record is offered its discard, not a promotion.

A review run's deliverable is the record it writes. One that ended without
writing it has its own promotion refused by the drain, naming the missing
record, and nothing the run can do will write that record now. A duty that
still offers the promotion names a command refused every time, so the
coordinator is sent round the same loop until the run is discarded by hand.
"""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reckon.crew import recovery, runs
from reckon.crew.recovery_review_acceptance import REVIEW_RECORD_MISSING
from tests.helpers.git import git as _git

obligations_module = importlib.import_module("reckon.crew.obligations")

PROJECT = "hollow-review-fixture"
SESSION = "coordinator-fixture"
OBSERVED_AT = datetime(2026, 12, 8, 21, 0, tzinfo=UTC)
REVIEW_RUN_ID = "r-20261208T190000000000-plan-review-of-fixture-plan"


@pytest.fixture()
def review_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    root = tmp_path / "repo"
    docs = root / "docs"
    (docs / "state" / PROJECT).mkdir(parents=True)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
        ("add", "seed.txt"),
        ("commit", "-q", "-m", "test: seed hollow review fixture"),
    ):
        _git(root, *arguments)
    (config_home / "mounts.json").write_text(json.dumps({PROJECT: str(docs)}))
    monkeypatch.setattr(obligations_module, "_utc_now", lambda: OBSERVED_AT)
    monkeypatch.setattr(
        runs, "drain", lambda *_args, **_kwargs: {"unreconciled_runs": 0}
    )
    manifest = tmp_path / "manifest.md"
    manifest.write_text(
        "node: plan-review-of-fixture-plan\nstatus: complete\ncommits: []\n",
        encoding="utf-8",
    )
    pointer = {
        "run_id": REVIEW_RUN_ID,
        "project": PROJECT,
        "session": SESSION,
        "phase": "complete",
        "process_alive": False,
        "launch": "in-harness",
        "role": "review",
        "repo": str(tmp_path / "repo"),
        "manifest_path": str(manifest),
        "node": {
            "id": "plan-review-of-fixture-plan",
            "plan": "fixture-plan",
            "role": "review",
            "time_budget": "20m",
            "write_paths": [],
        },
    }
    runs._write_json(runs.pointer_path(REVIEW_RUN_ID), pointer)
    row = recovery.classify_pointer(
        runs.read_pointer(REVIEW_RUN_ID), now_seconds=OBSERVED_AT.timestamp()
    )
    assert row["classification"] == "promotable", row
    return row


def _end_the_run() -> None:
    """Record the supervisor's exit, so the reviewer has ended."""
    exit_record = runs.run_dir(REVIEW_RUN_ID) / "exit.json"
    exit_record.parent.mkdir(parents=True, exist_ok=True)
    exit_record.write_text(
        json.dumps({"run_id": REVIEW_RUN_ID, "exit_code": 0}), encoding="utf-8"
    )


def _duty(monkeypatch: pytest.MonkeyPatch, row: dict) -> dict:
    monkeypatch.setattr(obligations_module, "_classified_rows", lambda _p: [row])
    result = obligations_module.obligations(PROJECT, SESSION)
    duties = [
        item for item in result["obligations"] if item.get("run_id") == REVIEW_RUN_ID
    ]
    assert len(duties) == 1, result["obligations"]
    return duties[0]


def test_an_ended_review_with_no_record_is_offered_a_discard(
    review_row: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    _end_the_run()

    duty = _duty(monkeypatch, review_row)

    assert duty["kind"] == "review-refused"
    assert duty["next_command"] == f"reckon crew discard --run {REVIEW_RUN_ID}"
    assert duty["reason"].startswith(REVIEW_RECORD_MISSING), duty["reason"]


def test_a_review_that_has_not_ended_keeps_its_promotion(
    review_row: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    duty = _duty(monkeypatch, review_row)

    assert duty["kind"] in {"review-ready", "promotable-stale"}
    assert "discard" not in duty["next_command"]
    assert not duty["reason"].startswith(REVIEW_RECORD_MISSING)
