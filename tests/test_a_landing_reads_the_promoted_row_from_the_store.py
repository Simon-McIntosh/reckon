"""A landing reads the run's promoted row from the run store.

A promotion keeps the run's row in the run store and no longer writes a
per-run document beside the ledger. The landing that declares a section done
after its merge asks for that row before writing anything, and when it looked
only for the per-run document it found nothing for a run the store records as
promoted. It then refused with "the run has no ledger row", so the section stayed
implementable and every request waiting on it stayed parked.

The test records a promoted row in a temporary run store with no per-run
document, and asserts the landing's row reader returns it and its guard no
longer refuses for want of a row. A second case keeps the per-run document
reader for a project whose store holds no row.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from reckon import ledger, run_store
from reckon.crew import pending_landing, queue_landing

PROJECT = "sample"
PLAN = "alpha"
RUN_ID = "r-20261203T000000000000-alpha-s1"


def _git(repository: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments], cwd=repository, check=True, capture_output=True, text=True
    )
    return completed.stdout.strip()


@pytest.fixture()
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    crew_home = tmp_path / "crew-home"
    crew_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(crew_home))
    monkeypatch.setenv("RECKON_RUN_STORE", str(crew_home / "crew" / "run_store.db"))

    repository = tmp_path / "checkout"
    docs = repository / "docs"
    (docs / "plans").mkdir(parents=True)
    (docs / "state" / PROJECT).mkdir(parents=True)
    (docs / "state" / PROJECT / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    (crew_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(docs)}), encoding="utf-8"
    )
    _git(repository, "init", "-q", "-b", "main")
    _git(repository, "config", "user.email", "worker@example.invalid")
    _git(repository, "config", "user.name", "Worker")
    (repository / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(repository, "add", "--", "seed.txt")
    _git(repository, "commit", "-q", "-m", "chore: seed")
    return repository


def _promoted_record(head: str) -> dict:
    record = ledger.build_record(
        run_id=RUN_ID,
        plan=PLAN,
        section="s1",
        node="alpha-s1",
        role="implement",
        gate="passed",
        commits=[head],
        completed_at="2026-12-03T00:00:00Z",
    )
    record["project"] = PROJECT
    record["promoted_revision"] = head
    return record


def _store_row(record: dict) -> None:
    with run_store.RunStore() as store, store._conn:
        identity, durable, detail = run_store._split_durable(record)
        store._conn.execute(
            run_store._RUNS_INSERT,
            (
                identity,
                *run_store._query_values(durable, detail, project=PROJECT),
                None,
                json.dumps(durable),
            ),
        )
        store._conn.execute(
            "INSERT INTO run_details (run_id, detail) VALUES (?, ?)",
            (identity, json.dumps(detail)),
        )


def _pointer(repository: Path) -> dict:
    return {
        "run_id": RUN_ID,
        "project": PROJECT,
        "repo": str(repository),
        "node": {"id": "alpha-s1", "plan": PLAN, "section": "s1"},
    }


def test_a_row_the_store_holds_is_the_landing_row(checkout: Path) -> None:
    head = _git(checkout, "rev-parse", "HEAD")
    _store_row(_promoted_record(head))
    per_run = ledger.run_path(
        PROJECT, RUN_ID, ledger._run_ledger_root(PROJECT, str(checkout))
    )
    assert not per_run.exists()

    row = queue_landing._ledger_row(_pointer(checkout), RUN_ID)

    assert row is not None
    assert row["run_id"] == RUN_ID
    assert queue_landing._promoted_row_head(_pointer(checkout), RUN_ID) == head
    refusal = pending_landing.landed_record_refusal(
        _pointer(checkout), RUN_ID, primary=head
    )
    assert "no ledger row" not in refusal
    assert refusal == ""


def test_a_per_run_document_still_answers_without_a_store_row(
    checkout: Path,
) -> None:
    head = _git(checkout, "rev-parse", "HEAD")
    per_run = ledger.run_path(
        PROJECT, RUN_ID, ledger._run_ledger_root(PROJECT, str(checkout))
    )
    per_run.parent.mkdir(parents=True, exist_ok=True)
    per_run.write_text(json.dumps(_promoted_record(head)), encoding="utf-8")

    row = queue_landing._ledger_row(_pointer(checkout), RUN_ID)

    assert row is not None
    assert row["promoted_revision"] == head


def test_a_run_neither_source_holds_has_no_row(checkout: Path) -> None:
    assert queue_landing._ledger_row(_pointer(checkout), RUN_ID) is None
    refusal = pending_landing.landed_record_refusal(_pointer(checkout), RUN_ID)
    assert "no ledger row" in refusal
