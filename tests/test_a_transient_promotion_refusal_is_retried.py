"""A promotion refused for a condition that clears is retried by the service.

Three refusals left runs delivered until a coordinator landed them by hand: a
figure review that had not been filed yet, a measurement receipt that was not
readable yet, and acceptance inputs that moved during judging and then settled.
Each refusal was terminal as the queue recorded it, so nothing judged the run
again against the state that replaced the one it refused.

A refusal whose cause clears without anyone acting is now owed a retry by the
service. The request is parked outside every promotion slot with the condition
it waits on, the pane draws the run as waiting rather than failed, and the next
attempt is taken once the back-off has elapsed. A refusal that states a finding
— an added regression here — ends no clock: it is raised to the coordinator as
before.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import (
    landing_measure,
    runs,
)
from reckon.crew import promotion_requests as requests
from reckon.crew import (
    recovery_classification as delivery_reading,
)
from reckon.crew import (
    recovery_review_acceptance as acceptance,
)
from reckon.crew import (
    review as review_module,
)

PROJECT = "transient-promotion-fixture"
SESSION = "fixture-session"
FIGURE_RUN = "r-20261130T100000000000-a-figure-review-is-filed-later"
RECEIPT_RUN = "r-20261130T100000000001-a-receipt-becomes-readable"
SETTLING_RUN = "r-20261130T100000000002-acceptance-inputs-settle"
REGRESSION_RUN = "r-20261130T100000000003-added-test-failure"
WAITED_RUNS = (FIGURE_RUN, RECEIPT_RUN, SETTLING_RUN)
ALL_RUNS = (*WAITED_RUNS, REGRESSION_RUN)

FIGURE_REFUSAL = "the stored figure review does not accept this head"

#: The phrase the receipt refusals carry. Read through ``getattr`` so the
#: negative control can collect this file against a revision that has no name
#: for the phrase yet.
_RECEIPT_UNREADABLE = getattr(
    landing_measure, "RECEIPT_UNREADABLE", "receipt unreadable"
)

#: The refusal `_measure_guard` renders when the job's result file could not be
#: opened: the scheduler reports the job terminal before its last write lands.
RECEIPT_REFUSAL = (
    "landing measure unreadable: the measurement raised MeasurementJobError: "
    f"measurement job 4711 {_RECEIPT_UNREADABLE}; log "
    "/work/run/landing.log: [Errno 2] No such file or directory: 'result.json'"
)

#: The refusal a gate that added a failure states. It names work the run must
#: repair, so no clock and no retry ends it.
REGRESSION_REFUSAL = (
    "added suite regression: tests/test_example.py::test_added failed 1/1 at "
    "head and 0/1 at base; logs: /tmp/after.log"
)


def _pointer(run_id: str, tree: Path) -> None:
    """The live pointer of a delivered run waiting for its promotion."""
    runs._write_json(
        runs.pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "session": SESSION,
            "repo": str(tree),
            "worktree": str(tree),
            "phase": "complete",
            "attempt": 1,
            "node": {
                "id": "a-transient-promotion-refusal-is-retried",
                "plan": "queued-work-needs-no-workaround",
                "section": "s63",
            },
        },
    )


def _promoted(run_id: str) -> dict:
    """The verdict a promotion that landed would return."""
    return {
        "run_id": run_id,
        "ok": True,
        "accepted": True,
        "promoted": True,
        "commits": ["a" * 40],
    }


def _execute(world: dict[str, bool], calls: dict[str, int]):
    """The promotion verdicts, keyed on the conditions the test clears.

    Each refusal is the one the real path raises for that condition: the figure
    guard's own sentence, the measurement's own exception, and acceptance's own
    moved-inputs verdict. The stub stands in for the whole landing, not for the
    classifier under test, so that the queue's own retry is what is measured.
    """

    def execute(request) -> dict:
        run_id = str(request["run_id"])
        calls[run_id] = calls.get(run_id, 0) + 1
        if run_id == FIGURE_RUN:
            if not world["figure_review"]:
                return {"accepted": False, "reason": FIGURE_REFUSAL}
            return _promoted(run_id)
        if run_id == RECEIPT_RUN:
            if not world["receipt"]:
                raise landing_measure.MeasurementJobError(RECEIPT_REFUSAL)
            return _promoted(run_id)
        if run_id == SETTLING_RUN:
            if world["inputs_moving"]:
                return acceptance._judge_again_on_moved_inputs(
                    run_id, {"attempt": 1}, {"attempt": 2}
                )
            return _promoted(run_id)
        return {"accepted": False, "reason": REGRESSION_REFUSAL}

    return execute


def _tick(service: requests.PromotionService) -> None:
    service.tick()
    service.settle(timeout=120)


def _make_due(run_id: str) -> None:
    """Move a parked request past its back-off, as the clock does."""
    path = requests._request_path(run_id)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["transient_refusal"]["retry_at"] = (
        datetime.now(UTC) - timedelta(seconds=1)
    ).isoformat()
    runs._write_json(path, record)


def _file_the_figure_review(run_id: str) -> None:
    """Write the figure review the guard was waiting for into its store."""
    path = review_module.review_path(
        PROJECT, run_id, rubric=review_module.FIGURE_REVIEW_RUBRIC
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    runs._write_json(
        path,
        {
            "project": PROJECT,
            "reviewed_run_id": run_id,
            "rubric": review_module.FIGURE_REVIEW_RUBRIC,
            "status": "parsed",
            "findings": [],
        },
    )


def _request(run_id: str) -> dict:
    return requests.read_promotion(run_id)


def test_a_transient_refusal_is_retried_until_it_lands(
    isolated_reckon_home: Path, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    for run_id in ALL_RUNS:
        _pointer(run_id, tree)
        requests.request_promotion(run_id, kind="acceptance")
    world = {"figure_review": False, "receipt": False, "inputs_moving": True}
    calls: dict[str, int] = {}
    service = requests.PromotionService(width=4, execute=_execute(world, calls))

    _tick(service)

    # The three whose condition is still clearing wait, visibly: the request
    # names the condition and the pane draws the run as waiting.
    for run_id in WAITED_RUNS:
        parked = _request(run_id)
        assert parked["phase"] == requests.WAITING, parked
        assert parked["transient_refusal"]["attempts"] == 1
        assert parked["transient_refusal"]["retry_at"] > datetime.now(UTC).isoformat()
        assert runs.read_pointer(run_id)["promotion_status"] == "promotion-waiting"
        # The pane draws the run as a waiting promotion, not as a failed one.
        pane = delivery_reading._delivery_reading(
            {"run_id": run_id}, {"classification": "promotable"}
        )
        assert pane["status"] == "promotion-queued", pane
        assert pane["phase"] == requests.WAITING, pane
        assert calls[run_id] == 1

    assert "figure review" in _request(FIGURE_RUN)["waiting_reason"]
    assert "measurement receipt" in _request(RECEIPT_RUN)["waiting_reason"]
    assert "acceptance inputs" in _request(SETTLING_RUN)["waiting_reason"]
    assert requests.promotion_queue_report()["parked"] == 3

    # The finding refusal is raised: it is the coordinator's, and the run reads
    # as refused rather than waiting.
    refused = _request(REGRESSION_RUN)
    assert refused["phase"] == requests.REFUSED, refused
    assert "added suite regression" in refused["error"]
    assert runs.read_pointer(REGRESSION_RUN)["promotion_status"] == "promotion-refused"
    duties = requests.failure_obligations(PROJECT, SESSION)
    assert any(
        duty["run_id"] == REGRESSION_RUN and duty["kind"] == "promotion-failed"
        for duty in duties
    ), duties

    # A second tick inside the back-off takes no attempt at all.
    _tick(service)
    for run_id in WAITED_RUNS:
        assert calls[run_id] == 1
        assert _request(run_id)["phase"] == requests.WAITING

    # The conditions clear, and the back-off elapses.
    for run_id in WAITED_RUNS:
        _make_due(run_id)
    _file_the_figure_review(FIGURE_RUN)
    world.update(figure_review=True, receipt=True, inputs_moving=False)
    _tick(service)

    # Each landed with no coordinator command in between.
    for run_id in WAITED_RUNS:
        receipt = _request(run_id)
        assert receipt["phase"] == requests.PROMOTED, receipt
        assert runs.read_pointer(run_id)["promotion_status"] == "promoted"
        assert calls[run_id] == 2

    # The fourth never retried: a finding is the coordinator's, and a later
    # sweep does not promote it either.
    _tick(service)
    assert _request(REGRESSION_RUN)["phase"] == requests.REFUSED
    assert calls[REGRESSION_RUN] == 1


def test_a_condition_that_never_clears_is_sent_to_a_coordinator(
    isolated_reckon_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retry is bounded: a run that never becomes readable is refused."""
    monkeypatch.setattr(requests, "TRANSIENT_REFUSAL_ATTEMPTS", 2, raising=False)
    tree = tmp_path / "tree"
    tree.mkdir()
    _pointer(FIGURE_RUN, tree)
    requests.request_promotion(FIGURE_RUN, kind="acceptance")
    world = {"figure_review": False, "receipt": False, "inputs_moving": True}
    calls: dict[str, int] = {}
    service = requests.PromotionService(width=1, execute=_execute(world, calls))

    _tick(service)
    assert _request(FIGURE_RUN)["phase"] == requests.WAITING
    _make_due(FIGURE_RUN)
    _tick(service)

    refused = _request(FIGURE_RUN)
    # The second attempt spent the bound, so the run is no longer waiting on a
    # condition: it is raised to the coordinator, naming what was tried.
    assert refused["phase"] == requests.REFUSED, refused
    assert "figure review" in refused["error"]
    assert "tried this 2 time(s)" in refused["error"]
    assert runs.read_pointer(FIGURE_RUN)["promotion_status"] == "promotion-refused"
    duties = requests.failure_obligations(PROJECT, SESSION)
    assert any(
        duty["run_id"] == FIGURE_RUN and duty["kind"] == "promotion-failed"
        for duty in duties
    ), duties
