"""A queued acceptance request does not settle a refused landing."""

from pathlib import Path

import pytest

from reckon.crew import obligations, promotion_requests, recovery, runs
from tests.helpers.git import git
from tests.test_a_landing_refused_duty_clears_on_merge import PROJECT, RUN, SESSION
from tests.test_a_landing_refused_duty_clears_on_merge import (
    delivery as landing_delivery,
)

delivery = landing_delivery


def _rows() -> list[dict]:
    return [
        row
        for row in obligations.obligations(PROJECT, SESSION)["obligations"]
        if row.get("run_id") == RUN
    ]


def _queue_acceptance() -> None:
    request = promotion_requests.request_promotion(RUN, kind="acceptance")
    assert request["phase"] == promotion_requests.REQUESTED, request
    row = recovery.classify_pointer(runs.read_pointer(RUN))
    assert row["delivery"]["status"] == "promotion-queued", row


@pytest.mark.parametrize("queued", [False, True])
def test_refusal_names_its_guard_and_remedy(
    delivery: dict[str, Path | str], queued: bool
) -> None:
    if queued:
        _queue_acceptance()

    rows = _rows()
    assert len(rows) == 1, rows
    [row] = rows
    assert row["kind"] == "landing-refused", row
    landing = runs.read_pointer(RUN)["admission_landing"]
    assert landing["guard"] in row["reason"], row
    assert landing["remedy"] in row["reason"], row
    assert f"crew resume --run {RUN}" in row["next_command"], row
    assert "--advice" in row["next_command"], row
    assert "crew complete" not in row["next_command"], row
    assert runs.pointer_path(RUN).exists()
    assert obligations.obligations(PROJECT, "another-session")["obligations"] == []


def test_landing_clears_the_queued_refusal(delivery: dict[str, Path | str]) -> None:
    _queue_acceptance()
    assert len(_rows()) == 1

    repo = Path(delivery["repo"])
    git(repo, "merge", "--no-ff", "-m", "test: land delivered marker", "delivery")
    assert git(repo, "show", "HEAD:marker.txt") == "delivered"

    assert _rows() == []


def test_new_judgement_clears_the_refusal_while_acceptance_waits(
    delivery: dict[str, Path | str],
) -> None:
    _queue_acceptance()
    assert len(_rows()) == 1
    pointer = runs.read_pointer(RUN)
    pointer["admission_landing"] = {"status": "attempting", "head": delivery["head"]}
    runs._write_json(runs.pointer_path(RUN), pointer)
    assert (
        promotion_requests.read_promotion(RUN)["phase"] == promotion_requests.REQUESTED
    )

    assert _rows() == []
