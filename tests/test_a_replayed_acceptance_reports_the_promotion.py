"""A replayed acceptance of a promoted run reports the promotion.

Promotion removes the run's live pointer after recording the run's row in the
run store, and a retention pass moves that row into the store's archive. A
replay of the acceptance request that follows either state finds no pointer.
It used to read the row only at the committed ledger path rows are no longer
kept at, so a promotion that had already happened was reported as refused for a
missing file there and its false refusal stood in the obligation list.

The replay now reads the promotion from the run store through its landing
index, which answers after retention has removed every copy of the run's row,
settles as already promoted and names the commit the landing recorded. A replay
for a run with no recorded promotion and no pointer is still refused, naming
the run.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon import ledger, run_store
from reckon.crew import promotion_requests as requests
from reckon.crew import runs
from tests.helpers.git import git

PROJECT = "replay-accept-fixture"
SESSION = "replay-accept-session"
RUN_ID = "r-20261130T090000000001-already-promoted-review"
UNPROMOTED_RUN_ID = "r-20261130T090000000002-never-promoted"
KEEPER_RUN_ID = "r-20261130T090000000003-still-committed"
PROMOTED_REVISION = "a" * 40
COMMITS = ["b" * 40, PROMOTED_REVISION]


@pytest.fixture()
def repository(tmp_path: Path, isolated_reckon_home: Path) -> Path:
    root = tmp_path / "repository"
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "Fixture"),
        ("config", "user.email", "fixture@example.invalid"),
        ("add", "seed.txt"),
        ("commit", "-q", "-m", "chore: seed the replay fixture"),
    ):
        git(root, *arguments)
    (isolated_reckon_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _store_promoted_run(run_id: str) -> None:
    """Record one promoted run in the store and nowhere else."""
    run_store.append(
        PROJECT,
        {
            "run_id": run_id,
            "project": PROJECT,
            "session": SESSION,
            "role": "review",
            "plan": "a-plan",
            "node": f"node-{run_id}",
            "backend": "native",
            "dispatched_at": "2026-11-30T08:00:00+00:00",
            "completed_at": "2026-11-30T08:30:00+00:00",
            "promoted_at": "2026-11-30T08:31:00+00:00",
            "promoted_by": "review-acceptance",
            "promoted_revision": PROMOTED_REVISION,
            "commits": list(COMMITS),
        },
    )
    assert run_store.stored_run_rows(PROJECT, run_ids=[run_id]), (
        "the fixture must hold the run in the store before the replay reads it"
    )


def _archive_path() -> Path:
    hot = run_store.store_path()
    return hot.with_name(f"{hot.stem}.archive{hot.suffix}")


def _retire_into_the_archive(run_id: str) -> None:
    """Move the row out of the hot store and into the store's archive."""
    before = datetime.now(tz=UTC) + timedelta(days=1)
    with run_store.RunStore() as store:
        report = store.retire(
            before=before, protected=set(), projects={PROJECT}, apply=True
        )
    assert run_id in report["retired"], report
    assert _archive_path().is_file(), "the archive must exist once a row was retired"
    hot = run_store.stored_run_rows(PROJECT, run_ids=[run_id]) or []
    assert any(str(row.get("run_id")) == run_id for row in hot), (
        "a retired row is still answered, from the archive"
    )


def _remove_every_copy_of_the_row(repository: Path, run_id: str) -> None:
    """Record a promotion as it does, then run every retention pass over it.

    The store's archive is itself rebuilt from the committed ledger, so a run
    whose document leaves the tree loses both copies of its row. The landing is
    kept apart from the row and is all that answers afterwards.
    """
    # A project whose documents all leave the tree is left alone by a rebuild,
    # so the fixture keeps one committed run beside the one being removed.
    ledger.append_run(
        PROJECT,
        {
            "run_id": KEEPER_RUN_ID,
            "project": PROJECT,
            "completed_at": "2026-11-30T08:30:00+00:00",
            "status": "complete",
        },
        root=repository,
        allow_create=True,
    )
    ledger.append_run(
        PROJECT,
        {
            "run_id": run_id,
            "project": PROJECT,
            "completed_at": "2026-11-30T08:30:00+00:00",
            "promoted_at": "2026-11-30T08:31:00+00:00",
            "promoted_by": "review-acceptance",
            "promoted_revision": PROMOTED_REVISION,
            "commits": list(COMMITS),
        },
        root=repository,
        allow_create=True,
    )
    document = ledger.run_path(PROJECT, run_id, repository)
    assert document.is_file(), "a promotion records the row before the pointer goes"
    _retire_into_the_archive(run_id)
    document.unlink()
    with run_store.RunStore() as store:
        store.durable_rows(PROJECT)
    assert not [
        row
        for row in run_store.stored_run_rows(PROJECT, run_ids=[run_id]) or ()
        if str(row.get("run_id") or "") == run_id
    ], "retention must have removed every copy of the row"
    assert run_store.promoted_revision(PROJECT, run_id) == PROMOTED_REVISION, (
        "the landing index must answer after the row is gone"
    )


def _replayed_acceptance(repository: Path, run_id: str) -> dict:
    """A request filed while the pointer was live, replayed after it has gone.

    The request is created while the pointer is live, as a coordinator's own
    acceptance would be, and the pointer is then removed exactly as promotion
    removes it. What remains is the request file and the run's stored record.
    """
    runs._write_json(
        runs.pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "session": SESSION,
            "repo": str(repository),
            "worktree": str(repository),
            "phase": "complete",
            "role": "review",
            "node": {"id": f"node-{run_id}", "role": "review", "write_paths": []},
        },
    )
    request = requests.request_promotion(run_id, kind="acceptance")
    assert request["phase"] == requests.REQUESTED, request
    assert request["project"] == PROJECT, request
    runs.pointer_path(run_id).unlink()
    assert not runs.pointer_path(run_id).exists()
    return request


def _settle_one(run_id: str) -> dict:
    """Drain the one queued request through the service and read its receipt."""
    service = requests.PromotionService(width=1)
    launched = service.tick()
    assert launched == [run_id], launched
    service.settle(timeout=60)
    return requests.read_promotion(run_id)


def _assert_already_promoted(receipt: dict) -> None:
    assert receipt["phase"] == requests.PROMOTED, receipt
    assert not receipt.get("error"), receipt
    result = receipt["result"]
    assert result["already_promoted"] is True, result
    assert result["promoted"] is True, result
    # The recorded promotion is named: the row's commit, never a guess.
    assert result["promoted_revision"] == PROMOTED_REVISION, result
    assert result["record"]["promoted_revision"] == PROMOTED_REVISION, result
    assert receipt["commits"] == COMMITS, receipt


def test_a_replayed_acceptance_of_a_promoted_run_settles_as_promoted(repository):
    _store_promoted_run(RUN_ID)
    _replayed_acceptance(repository, RUN_ID)

    receipt = _settle_one(RUN_ID)

    _assert_already_promoted(receipt)


def test_a_replayed_acceptance_reads_a_promotion_moved_to_the_archive(repository):
    _store_promoted_run(RUN_ID)
    _retire_into_the_archive(RUN_ID)
    _replayed_acceptance(repository, RUN_ID)

    receipt = _settle_one(RUN_ID)

    _assert_already_promoted(receipt)


def test_a_replayed_acceptance_reads_a_landing_whose_row_is_gone(repository):
    _remove_every_copy_of_the_row(repository, RUN_ID)
    _replayed_acceptance(repository, RUN_ID)

    receipt = _settle_one(RUN_ID)

    assert receipt["phase"] == requests.PROMOTED, receipt
    result = receipt["result"]
    assert result["already_promoted"] is True, result
    assert result["promoted"] is True, result
    assert result["promoted_revision"] == PROMOTED_REVISION, result


def test_a_replay_for_a_run_with_no_recorded_promotion_is_refused_by_name(repository):
    _replayed_acceptance(repository, UNPROMOTED_RUN_ID)

    receipt = _settle_one(UNPROMOTED_RUN_ID)

    assert receipt["phase"] == requests.REFUSED, receipt
    assert UNPROMOTED_RUN_ID in str(receipt.get("error") or ""), receipt
    assert requests._request_path(UNPROMOTED_RUN_ID).exists(), (
        "a refusal stays readable as an obligation"
    )


def test_the_legacy_committed_row_is_still_read(repository):
    """A project may still keep the row at the ledger file the store replaced."""
    _replayed_acceptance(repository, RUN_ID)
    path = ledger.run_path(PROJECT, RUN_ID, repository)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "run_id": RUN_ID,
                "project": PROJECT,
                "promoted_by": "review-acceptance",
                "promoted_revision": PROMOTED_REVISION,
                "commits": list(COMMITS),
            }
        ),
        encoding="utf-8",
    )

    receipt = _settle_one(RUN_ID)

    assert receipt["phase"] == requests.PROMOTED, receipt
    assert receipt["result"]["already_promoted"] is True, receipt
    assert receipt["result"]["promoted_revision"] == PROMOTED_REVISION, receipt
