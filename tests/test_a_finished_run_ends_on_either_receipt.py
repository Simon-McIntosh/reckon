"""A finished review run is ended whichever of its exit receipts records it.

A supervisor writes each attempt's end twice: an immutable
``attempt-N-exit.json`` receipt and the canonical ``exit.json`` exposed beside
the current worker record. The canonical file is the one a later writer can
remove, so a review whose only remaining receipt is its attempt's stayed
``promotion-waiting`` for an hour with the reason that its supervisor had
recorded no exit, and could never be accepted as ended.

- a review run whose only receipt is its attempt's is ended, and its promotion
  proceeds;
- a canonical receipt that names a different run is not this run's exit, so the
  review is still left waiting.

The fixture runs a temporary crew home and repository and asserts afterwards
that the workstation's real crew pointer directory is untouched.
"""

from __future__ import annotations

import json
from pathlib import Path

from reckon import ledger
from reckon.crew import promotion_requests as requests
from reckon.crew import recovery
from reckon.crew import recovery_review_acceptance as acceptance
from reckon.crew.runs import pointer_path, run_dir
from tests.test_review_promotion_waits_for_its_record import (
    FIRST_REVIEWED_RUN_ID,
    FIRST_RUN_ID,
    PROJECT,
    SECOND_REVIEWED_RUN_ID,
    SECOND_RUN_ID,
    _store_record,
    _write_pointer,
)
from tests.test_review_promotion_waits_for_its_record import (
    repository as review_repository,
)

repository = review_repository


def _set_attempt(run_id: str, attempt: int) -> None:
    pointer = requests.runs.read_pointer(run_id)
    pointer["attempt"] = attempt
    requests.runs._write_json(pointer_path(run_id), pointer)


def _write_attempt_receipt(
    run_id: str, attempt: int, *, receipt_run_id: str | None = None
) -> Path:
    """Record the attempt's launch and its end, leaving no canonical receipt."""
    directory = Path(run_dir(run_id))
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "attempt.json").write_text(
        json.dumps({"run_id": run_id, "attempt": attempt}), encoding="utf-8"
    )
    receipt = directory / f"attempt-{attempt}-exit.json"
    receipt.write_text(
        json.dumps(
            {
                "run_id": receipt_run_id or run_id,
                "attempt": attempt,
                "exit_code": 0,
            }
        ),
        encoding="utf-8",
    )
    return receipt


def _sweep() -> dict:
    return recovery.dispatch_awaiting_reviews(
        project=PROJECT,
        launcher=lambda *args, **kwargs: 0,
        promotions=requests.PromotionRequests(),
    )


def test_a_review_run_ends_on_its_attempt_receipt(
    repository: Path, tmp_path: Path
) -> None:
    """The attempt's receipt alone records the end, so the promotion proceeds."""
    _write_pointer(repository, tmp_path, FIRST_RUN_ID, FIRST_REVIEWED_RUN_ID, pid=None)
    _store_record(FIRST_RUN_ID, FIRST_REVIEWED_RUN_ID)
    _write_attempt_receipt(FIRST_RUN_ID, 2)
    _set_attempt(FIRST_RUN_ID, 2)
    assert not (Path(run_dir(FIRST_RUN_ID)) / "exit.json").exists()

    pointer = requests.runs.read_pointer(FIRST_RUN_ID)
    state, reason, record = acceptance.review_self_state(pointer)
    assert (state, reason) == (acceptance.REVIEW_SELF_READY, ""), reason
    assert record is not None

    report = _sweep()
    assert report["promotion_requested"] == [FIRST_RUN_ID], report
    assert FIRST_RUN_ID not in [
        entry["run_id"] for entry in report["review_self_waiting"]
    ], report

    service = requests.PromotionService(width=1)
    service.tick()
    service.settle(timeout=120)

    receipt = requests.read_promotion(FIRST_RUN_ID)
    assert receipt["phase"] == requests.PROMOTED, receipt
    assert not pointer_path(FIRST_RUN_ID).exists()
    [row] = ledger.runs(PROJECT, root=repository)
    assert row["promoted_by"] == "review-self"


def test_a_canonical_receipt_naming_another_run_leaves_the_review_waiting(
    repository: Path, tmp_path: Path
) -> None:
    """A receipt that names someone else is not this run's recorded exit."""
    _write_pointer(
        repository, tmp_path, SECOND_RUN_ID, SECOND_REVIEWED_RUN_ID, pid=None
    )
    _store_record(SECOND_RUN_ID, SECOND_REVIEWED_RUN_ID)
    directory = Path(run_dir(SECOND_RUN_ID))
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "exit.json").write_text(
        json.dumps({"run_id": "r-20261113T100000000009-someone-else", "exit_code": 0}),
        encoding="utf-8",
    )
    _set_attempt(SECOND_RUN_ID, 1)

    pointer = requests.runs.read_pointer(SECOND_RUN_ID)
    state, reason, _ = acceptance.review_self_state(pointer)
    assert state == acceptance.REVIEW_SELF_WAITING, reason
    assert "recorded no exit" in reason
