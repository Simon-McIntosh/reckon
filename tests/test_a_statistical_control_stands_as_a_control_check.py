"""A statistical control stands as a review's control check.

A gating review must state the outcome its control reached, and a control is
not always a code mutation. A code mutation states its outcome by reddening a
test; a statistical control states its outcome by rejecting, failing or
holding the hypothesis it tested. Both are the element the promotion needs, so
both are accepted. A line that names a control and stops states no outcome and
is still refused, which is what keeps a field filled with a word from passing
as evidence. A coordinator whose stored review documented only the code-mutation
form can amend the record's control check through ``crew repair``: the
amendment keeps the old text, the new text, the session that made it and the
reason, and the promotion check reads the amended record.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon.cli import main as cli_main
from reckon.crew import review as review_module
from reckon.crew import runs

PROJECT = "control-fixture"
REVIEWED_RUN = "r-20261214T000000000000-statistical-control"
SESSION = "session-that-owns-the-review"

# A statistical control whose test statistic is stated, a code mutation that
# reddened a named test, and a line that names a control but reaches no
# outcome.
STATISTICAL_OUTCOME = (
    "the shuffled-label control was rejected (permutation p=0.008 over 10,000 shuffles)"
)
CODE_MUTATION_OUTCOME = "the declared mutation reddened test_ranks_differ"
NO_OUTCOME = "the declared mutation"


def _review_text(control_check: str) -> str:
    lines = [f"SCORE {dimension}: 18" for dimension in review_module.REVIEW_DIMENSIONS]
    lines.extend(
        (
            "REDERIVED: the manifest's gate result re-derived as 1 passed from its log",
            "GATE_RERUN: the recorded gate at the reviewed head: passed",
            f"CONTROL_CHECK: {control_check}",
        )
    )
    return "\n".join(lines)


def _record(control_check: str, review_run_id: str, head_digit: str) -> dict:
    record = review_module.parse_review(_review_text(control_check))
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
    return record


def _store_review(control_check: str, review_run_id: str, head_digit: str) -> Path:
    """Store one parsed review of the run through the public store."""
    return review_module.store_review(_record(control_check, review_run_id, head_digit))


def _store_for_repair(control_check: str, review_run_id: str) -> Path:
    """Write one parsed review where ``crew repair`` reaches it.

    A run review is delivered into the reviewed run's own review-records
    directory, named for that run, which is the location the repair accepts.
    """
    directory = review_module.run_review_record_directory(runs.run_dir(REVIEWED_RUN))
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{REVIEWED_RUN}.json"
    path.write_text(
        json.dumps(_record(control_check, review_run_id, "5")), encoding="utf-8"
    )
    return path


@pytest.fixture()
def crew_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "crew-home"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    return home


def test_a_statistical_control_states_the_control_check(crew_home: Path) -> None:
    path = _store_review(STATISTICAL_OUTCOME, "r-20261214T010000000000-review-a", "2")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert review_module.positive_control_shortfall(stored) == []


def test_a_code_mutation_control_states_the_control_check(crew_home: Path) -> None:
    path = _store_review(CODE_MUTATION_OUTCOME, "r-20261214T010000000000-review-b", "3")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert review_module.positive_control_shortfall(stored) == []


def test_a_control_named_without_an_outcome_is_refused(crew_home: Path) -> None:
    path = _store_review(NO_OUTCOME, "r-20261214T010000000000-review-c", "4")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert review_module.positive_control_shortfall(stored) == ["a control check"]


def test_a_refused_control_check_is_amended_through_crew_repair(
    crew_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION)
    path = _store_for_repair(NO_OUTCOME, "r-20261214T010000000000-review-d")
    reason = "the control reached a rejected null; record its outcome"
    assert review_module.positive_control_shortfall(
        json.loads(path.read_text(encoding="utf-8"))
    ) == ["a control check"]

    result = CliRunner().invoke(
        cli_main,
        [
            "crew",
            "repair",
            "--review",
            "--run",
            REVIEWED_RUN,
            "--record",
            str(path),
            "--set",
            f"control_check={STATISTICAL_OUTCOME}",
            "--reason",
            reason,
            "--pretty",
        ],
    )
    assert result.exit_code == 0, result.output

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["control_check"] == STATISTICAL_OUTCOME
    amendment = stored["control_check_repair"]
    assert amendment["old"] == NO_OUTCOME
    assert amendment["new"] == STATISTICAL_OUTCOME
    assert amendment["session"] == SESSION
    assert amendment["reason"] == reason
    assert review_module.positive_control_shortfall(stored) == []
