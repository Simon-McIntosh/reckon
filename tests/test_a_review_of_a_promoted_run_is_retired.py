"""A queued review whose subject has been promoted is retired before it launches.

A review run writes its record into the reviewed run's ``review-records``
directory, so its only writable path lives under a run that a promotion
removes from the fleet. A review held for lane allowance across a promotion is
therefore undispatchable when the lane reopens: the launch is refused, and the
request sits queued until an admission pass discards it. The discard is recorded
where the archive rather than the session reads it, so the session that was
waiting learns nothing and its obligations keep counting a refusal that no
repair clears.

These cases drive one admission pass over such a request. The subject's
promotion record is on disk while the review carries no recorded refusal,
because its launch has not been attempted yet. The pass retires the request
before the launch, the review's pointer goes, the session's follower draws one
row for the departure naming the reviewed run, and the session's obligations
carry nothing for either run. The sibling case is a review of a run still in
the fleet, which is admitted exactly as before.

The negative control runs this module at the unchanged base revision: there the
pass attempts the launch, the launch is refused, and the session's obligations
name the review as refused.
"""

# ruff: noqa: F811 - the fixture is imported and also named as each test's parameter.

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from reckon import ledger
from reckon.crew import obligations, promotion, queue_admission, runs
from reckon.crew.node import CrewError, TaskNode
from tests.test_a_held_request_stays_queued import _fleet, _stream_rows
from tests.test_a_queued_run_is_admitted import (  # noqa: F401 - fixture
    _config_for,
    _lane_document,
    admit_repo,
)

PROJECT = "proj"
SESSION = "coordinator-a"
PROMOTED_HEAD = "b818dab4d60ff8048ccfc03cd9ecb04d1286d3f9"

SUBJECT_RUN = "r-fixture-review-subject"
REVIEW_RUN = "r-fixture-review-promoted-subject"
LIVE_RUN = "r-fixture-review-subject-live"
LIVE_REVIEW_RUN = "r-fixture-review-live-subject"


def _record_path(subject: str) -> Path:
    """The one write path a review declares: its subject's record directory."""
    return runs.run_dir(subject) / "review-records" / f"{subject}.figure.json"


def _promote(repository: Path, run_id: str) -> None:
    """Write the subject's promotion record where a promotion writes it."""
    row = {"run_id": run_id, "project": PROJECT, "promoted_revision": PROMOTED_HEAD}
    ledger.run_path(PROJECT, run_id, repository).parent.mkdir(
        parents=True, exist_ok=True
    )
    ledger.write_run_file(PROJECT, row, repository)
    assert runs._promoted_record_project(run_id, PROJECT) == PROJECT, (
        "the promotion record is not read back by the lookup under test"
    )


def _review_request(repository: Path, *, run_id: str, subject: str) -> dict:
    node = TaskNode(
        id=f"review-of-{subject}",
        role="review",
        goal=f"attach a figure review to run {subject}",
        plan="plan-a",
        section="dispatch",
        done_when=(
            "pytest tests/test_a_review_of_a_promoted_run_is_retired.py reports passed"
        ),
        write_paths=[str(_record_path(subject))],
        time_budget="20m",
        spec_level="exact",
    )
    joined = datetime.now(UTC).isoformat()
    return {
        "run_id": run_id,
        "project": PROJECT,
        "session": SESSION,
        "repo": str(repository),
        "node": node.as_dict(),
        "backend": "clive",
        "launch": "cli",
        "local": True,
        "phase": "queued",
        "queued_at": joined,
        "created_at": joined,
    }


def _queue_review(repository: Path, *, run_id: str, subject: str) -> None:
    runs.queue_dispatch(_review_request(repository, run_id=run_id, subject=subject))


def _live_subject(repository: Path, run_id: str) -> None:
    """Leave one subject in the fleet, so its review stays dispatchable."""
    runs._write_json(
        runs.pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "session": SESSION,
            "repo": str(repository),
            "node": {
                "id": "figure-continuation",
                "role": "implement",
                "goal": "produce the figure",
                "plan": "plan-a",
                "section": "dispatch",
                "done_when": "the figure lands",
                "write_paths": ["docs/figures/a.svg"],
                "time_budget": "20m",
                "spec_level": "exact",
            },
            "phase": "running",
            "queued_at": datetime.now(UTC).isoformat(),
            "created_at": datetime.now(UTC).isoformat(),
        },
    )


def _refusing_launcher(attempted: list):
    """Record the attempt, then refuse as the vanished record path does."""

    def launch(plan, *, log_path, stderr_path, prompt_path):
        attempted.append(plan)
        raise CrewError(
            "node is not dispatchable - scoped: write path "
            f"{str(_record_path(SUBJECT_RUN))!r} is unreachable in resolved "
            "sandbox tier 'read-only'; writable grants: none"
        )

    return launch


def _launcher(attempted: list):
    def launch(plan, *, log_path, stderr_path, prompt_path):
        attempted.append(plan)
        return 0

    return launch


def _lane(
    admit_repo: Path, tmp_path: Path, resolve_config: dict, *, slots: float = 1
) -> None:
    resolve_config["roles"]["review"] = {}
    resolve_config["backends"]["clive"]["lane_document"] = str(
        _lane_document(tmp_path, worker_slots=slots)
    )


def _duties() -> list[dict]:
    return obligations.obligations(PROJECT, SESSION)["obligations"]


def _names(rows: list[dict], *run_ids: str) -> list[dict]:
    return [
        row
        for row in rows
        if any(run_id in json.dumps(row, sort_keys=True) for run_id in run_ids)
    ]


def _review_rows(events: list, run_id: str) -> list[dict]:
    """The rendered rows the seat draws for one run from the folded events."""
    rows = []
    for snapshot, previous, current, counts in events:
        row = runs._stream_transition(
            PROJECT,
            snapshot=snapshot,
            previous=previous,
            current=current,
            counts=counts,
            pointers=[snapshot],
        )
        if row.get("run_id") == run_id:
            rows.append(row)
    return rows


def test_a_review_of_a_promoted_run_is_retired_before_its_launch(
    admit_repo: Path, tmp_path: Path
) -> None:
    config, resolve = _config_for()
    _lane(admit_repo, tmp_path, config)
    _promote(admit_repo, SUBJECT_RUN)
    _queue_review(admit_repo, run_id=REVIEW_RUN, subject=SUBJECT_RUN)
    # The premise: no refusal has been recorded, because the review has never
    # been launched. This is the queued request the lane held across a
    # promotion, which the existing refused-review retirement cannot see.
    assert not runs.read_pointer(REVIEW_RUN).get("failure")
    assert not runs.pointer_path(SUBJECT_RUN).exists()

    before = _fleet(PROJECT)
    attempted: list = []

    result = queue_admission.admit_once(
        config_for=resolve, launcher=_refusing_launcher(attempted)
    )

    after = _fleet(PROJECT)
    assert attempted == [], "the pass must retire the review before any launch"
    assert not runs.pointer_path(REVIEW_RUN).exists(), "the review leaves the fleet"
    assert promotion.discard_recorded(REVIEW_RUN), "the departure is recorded"
    assert result["launched"] == []
    assert result["retired"] == [REVIEW_RUN]

    rows = _review_rows(_stream_rows(before, after), REVIEW_RUN)
    assert len(rows) == 1, f"expected one follower row, got {rows}"
    row = rows[0]
    assert row["from_state"] == "queued"
    assert row["to_state"] == "discarded"
    assert row["reviewed_run_id"] == SUBJECT_RUN, "the row names the subject run"

    assert _names(_duties(), REVIEW_RUN, SUBJECT_RUN) == []


def test_the_retirement_is_reported_once(admit_repo: Path, tmp_path: Path) -> None:
    """A second pass draws no row and raises nothing for the retired review."""
    config, resolve = _config_for()
    _lane(admit_repo, tmp_path, config)
    _promote(admit_repo, SUBJECT_RUN)
    _queue_review(admit_repo, run_id=REVIEW_RUN, subject=SUBJECT_RUN)
    queue_admission.admit_once(config_for=resolve, launcher=_refusing_launcher([]))

    before = _fleet(PROJECT)
    second = queue_admission.admit_once(
        config_for=resolve, launcher=_refusing_launcher([])
    )

    assert second["retired"] == []
    assert _review_rows(_stream_rows(before, _fleet(PROJECT)), REVIEW_RUN) == []
    assert _names(_duties(), REVIEW_RUN, SUBJECT_RUN) == []


def test_a_review_of_a_live_run_is_still_admitted(
    admit_repo: Path, tmp_path: Path
) -> None:
    """The retirement's other half: a subject still in the fleet launches."""
    config, resolve = _config_for()
    _lane(admit_repo, tmp_path, config, slots=2)
    _live_subject(admit_repo, LIVE_RUN)
    _queue_review(admit_repo, run_id=LIVE_REVIEW_RUN, subject=LIVE_RUN)
    attempted: list = []

    result = queue_admission.admit_once(
        config_for=resolve, launcher=_launcher(attempted)
    )

    assert result["launched"] == [LIVE_REVIEW_RUN]
    assert result["retired"] == []
    assert len(attempted) == 1
    assert not promotion.discard_recorded(LIVE_REVIEW_RUN)
