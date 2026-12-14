"""A control outcome is accepted only as the whole word.

A gating review's control check is accepted when it states the outcome its
control reached: a code mutation that reddened a test, or a statistical
control that was rejected, failed or held. The outcome is a verb, so every
tense of it counts. A word that merely *begins* with one is a different word:
a control's holder, its holdings, or a ``failure_count`` field each name the
control without stating any outcome, and a check that does so is still refused
for the same reason a check naming a control and stopping is refused.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon.crew import review as review_module

PROJECT = "control-word-fixture"
REVIEWED_RUN = "r-20261214T000000000000-control-word"

# Checks whose words begin with an outcome but state none of it: the outcome
# word is a different word here, naming the control's holder or a field.
PREFIX_ONLY_CHECKS = (
    "the control's holder signed it",
    "its holdings are listed",
    "the failure_count field is present",
)

# The accepted cases of §2 and §7, kept beside the new ones so a narrowed
# vocabulary that refuses them is caught here too.
ACCEPTED_CHECKS = (
    "the shuffled-label control was rejected (permutation p=0.008 over 10,000 shuffles)",
    "the declared mutation reddened test_ranks_differ",
    "the shuffled-label control holds at p = 0.41",
    "the null hypothesis holds",
)

# The refused cases of §2 and §7: a control named with no outcome at all.
REFUSED_CHECKS = (
    "the declared mutation",
    "the shuffled-label control",
)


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


@pytest.mark.parametrize("control_check", PREFIX_ONLY_CHECKS)
def test_a_word_that_begins_with_an_outcome_states_none(
    crew_home: Path, control_check: str
) -> None:
    path = _store_review(control_check, "r-20261214T030000000000-prefix", "2")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["control_check"] == control_check
    assert review_module.positive_control_shortfall(stored) == ["a control check"]


@pytest.mark.parametrize("control_check", ACCEPTED_CHECKS)
def test_an_outcome_word_still_states_the_control_check(
    crew_home: Path, control_check: str
) -> None:
    path = _store_review(control_check, "r-20261214T030000000000-accepted", "3")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert review_module.positive_control_shortfall(stored) == []


@pytest.mark.parametrize("control_check", REFUSED_CHECKS)
def test_a_control_named_with_no_outcome_is_still_refused(
    crew_home: Path, control_check: str
) -> None:
    path = _store_review(control_check, "r-20261214T030000000000-refused", "4")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert review_module.positive_control_shortfall(stored) == ["a control check"]
