"""A control that holds is accepted as a review's control check.

A gating review must state the outcome its control reached, and a statistical
control states it by rejecting, failing or holding the hypothesis it tested.
The outcome is the verb, not one spelling of it, so a control check that says
the control *holds* states the same element as one that says it *held*, and a
reviewer writing in the present tense is not refused for the tense. A line that
names a control and stops still states no outcome and is still refused.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon.crew import review as review_module

PROJECT = "control-tense-fixture"
REVIEWED_RUN = "r-20261214T000000000000-control-tense"

# A statistical control stated in the present tense, the plainest such line,
# a code mutation, and two lines that name a control and state no outcome.
HOLDS_WITH_STATISTIC = "the shuffled-label control holds at p = 0.41"
HOLDS_PLAINLY = "the null hypothesis holds"
CODE_MUTATION_OUTCOME = "the declared mutation reddened test_ranks_differ"
NO_OUTCOME = "the declared mutation"
NO_OUTCOME_NAMING_A_CONTROL = "the shuffled-label control"


def _store_review(control_check: str, review_run_id: str, head_digit: str) -> Path:
    lines = [f"SCORE {dimension}: 18" for dimension in review_module.REVIEW_DIMENSIONS]
    lines.extend(
        (
            "REDERIVED: the manifest's gate result re-derived as 1 passed from its log",
            "GATE_RERUN: the recorded gate at the reviewed head: passed",
            f"CONTROL_CHECK: {control_check}",
        )
    )
    record = review_module.parse_review("\n".join(lines))
    record.update(
        {
            "project": PROJECT,
            "reviewed_run_id": REVIEWED_RUN,
            "review_run_id": review_run_id,
            "reviewed_base_sha": "1" * 40,
            "reviewed_head_sha": head_digit * 40,
            "added_failure_count": 0,
            "added_failure_ids": [],
        }
    )
    return review_module.store_review(record)


@pytest.fixture()
def crew_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "crew-home"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    return home


def test_a_control_that_holds_with_a_statistic_is_accepted(crew_home: Path) -> None:
    path = _store_review(HOLDS_WITH_STATISTIC, "r-20261214T020000000000-review-a", "2")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["control_check"] == HOLDS_WITH_STATISTIC
    assert review_module.positive_control_shortfall(stored) == []


def test_a_control_that_holds_plainly_is_accepted(crew_home: Path) -> None:
    path = _store_review(HOLDS_PLAINLY, "r-20261214T020000000000-review-b", "3")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["control_check"] == HOLDS_PLAINLY
    assert review_module.positive_control_shortfall(stored) == []


def test_a_code_mutation_control_is_still_accepted(crew_home: Path) -> None:
    path = _store_review(CODE_MUTATION_OUTCOME, "r-20261214T020000000000-review-c", "4")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert review_module.positive_control_shortfall(stored) == []


@pytest.mark.parametrize("control_check", [NO_OUTCOME, NO_OUTCOME_NAMING_A_CONTROL])
def test_a_control_named_without_an_outcome_is_still_refused(
    crew_home: Path, control_check: str
) -> None:
    path = _store_review(control_check, "r-20261214T020000000000-review-d", "5")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert review_module.positive_control_shortfall(stored) == ["a control check"]
