"""A disposition reaches the staging store's copy of the review it answers.

A review is kept in the committed tree and in the host's staging store, and the
review gate and the re-review guard read the staging copy. When the disposition
writer selected the committed record, the staging copy kept the review's old
body: on 29 November an imas-efit run's disposed blocking finding still refused
the run's re-review, because the copy the guard read carried no dispositions.
The answer is now carried to the staging copy of the same review run too.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon.crew import review, review_dispositions

PROJECT = "proj"
RUN = "r-20261124T063650492674-some-node"
REVIEW_RUN = "r-20261124T111105652431-review-of-some-node"
HEAD = "e49ec64133412da9aa4c75830267b0e7cb4af156"


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "crew-home"))


def _body(review_run: str = REVIEW_RUN) -> dict:
    return {
        "reviewed_run_id": RUN,
        "review_run_id": review_run,
        "reviewed_head_sha": HEAD,
        "status": "parsed",
        "findings": [{"text": "blocking: a defect", "severity": "blocking"}],
    }


def _staging(review_run: str = REVIEW_RUN) -> Path:
    path = review.review_path(PROJECT, RUN, reviewed_head_sha=HEAD)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_body(review_run)), encoding="utf-8")
    return path


def _answered() -> dict:
    record = _body()
    record[review.FINDING_DISPOSITIONS_KEY] = {
        "0": {
            "kind": "exempted",
            "reason": "answered",
            "recorded_at": "2026-11-29T14:49:00Z",
        }
    }
    return record


def test_the_staging_copy_gains_the_answer(tmp_path: Path) -> None:
    staging = _staging()
    committed = tmp_path / "committed" / f"{REVIEW_RUN}.json"
    committed.parent.mkdir(parents=True)
    record = _answered()
    committed.write_text(json.dumps(record), encoding="utf-8")

    updated = review_dispositions._carry_answer_to_store_copies(
        PROJECT, RUN, record, review.FINDING_DISPOSITIONS_KEY, committed
    )

    assert updated == [staging]
    stored = json.loads(staging.read_text(encoding="utf-8"))
    assert stored[review.FINDING_DISPOSITIONS_KEY]["0"]["kind"] == "exempted"


def test_a_copy_of_another_review_run_is_left_alone(tmp_path: Path) -> None:
    staging = _staging(review_run="r-20261123T000000000000-review-of-another")
    before = staging.read_text(encoding="utf-8")

    updated = review_dispositions._carry_answer_to_store_copies(
        PROJECT,
        RUN,
        _answered(),
        review.FINDING_DISPOSITIONS_KEY,
        tmp_path / "elsewhere.json",
    )

    assert updated == []
    assert staging.read_text(encoding="utf-8") == before


def test_the_file_just_written_is_not_written_again() -> None:
    staging = _staging()
    updated = review_dispositions._carry_answer_to_store_copies(
        PROJECT, RUN, _answered(), review.FINDING_DISPOSITIONS_KEY, staging
    )
    assert updated == []


def test_an_answer_already_present_writes_nothing(tmp_path: Path) -> None:
    staging = _staging()
    record = _answered()
    staging.write_text(json.dumps(record), encoding="utf-8")
    updated = review_dispositions._carry_answer_to_store_copies(
        PROJECT,
        RUN,
        record,
        review.FINDING_DISPOSITIONS_KEY,
        tmp_path / "elsewhere.json",
    )
    assert updated == []


def test_disposing_again_brings_a_stale_staging_copy_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = _staging()
    committed = tmp_path / "committed" / f"{REVIEW_RUN}.json"
    committed.parent.mkdir(parents=True)
    record = _answered()
    committed.write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(
        review_dispositions,
        "stored_record",
        lambda *args, **kwargs: (committed, json.loads(committed.read_text())),
    )

    review_dispositions._write_disposition_against_finding(
        PROJECT,
        RUN,
        0,
        record[review.FINDING_DISPOSITIONS_KEY]["0"],
    )

    stored = json.loads(staging.read_text(encoding="utf-8"))
    assert stored[review.FINDING_DISPOSITIONS_KEY]["0"]["kind"] == "exempted"
