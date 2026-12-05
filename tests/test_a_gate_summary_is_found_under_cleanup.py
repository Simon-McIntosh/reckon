"""A gate log closed by its wrapper's exit line still reads as passed.

A gate job runs a script whose own capture appends the gate's ``EXIT=<n>``
record, and the ``srun`` wrapper around that script appends a second one. The
log therefore ends with two closing records and nothing between them. The
run-cutter read the second-to-last record as the start of a further run, so the
run it returned held only the wrapper's closing line: a log stating
``61 passed`` was refused as reaching no pytest summary. Both records close the
run above them, so the last run is the same text whichever of them is counted.

The cases below hold the shapes apart: a log the wrapper closed twice is
accepted; a log stating no summary at all is still refused; a capture holding
several test processes into one log still sums each process's figures, with and
without the wrapper's closing record; and two genuine attempts at one suite
still read the last.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon.crew import review
from reckon.crew.node import CrewError
from reckon.crew.promotion_evidence import _require_gate_log_agrees

PYTEST_COMMAND = (
    "PYTHONPATH=. .venv/bin/python -m pytest -p no:cacheprovider -q tests/test_x.py"
)

# The shape the refusals were reported on: the gate script's own closing record
# and the wrapper's, with nothing between them after the summary.
WRAPPER_CLOSED = """\
# command: PYTHONPATH=. .venv/bin/python -m pytest -p no:cacheprovider -q tests/test_x.py
============================= test session starts ==============================
collected 61 items
tests/test_x.py ............................................................. [100%]
61 passed in 39.18s
EXIT=0
EXIT=0
"""

# The same job closed the same way, but the run never reached its summary.
NO_SUMMARY = """\
# command: PYTHONPATH=. .venv/bin/python -m pytest -p no:cacheprovider -q tests/test_x.py
============================= test session starts ==============================
collected 61 items
tests/test_x.py ...F
EXIT=1
EXIT=1
"""


def _process(name: str, summary: str, rc: int) -> str:
    return (
        f"# ---- process: {name} ----\n"
        f"{summary}\n"
        f"# ---- process exit: {name} rc={rc} ----\n"
    )


def _multi_process(wrapper_closed: bool) -> str:
    tail = "EXIT=1\nEXIT=1\n" if wrapper_closed else "EXIT=1\n"
    return (
        "# command: python -m pytest -q tests/test_a.py tests/test_b.py\n"
        + _process("tests/test_a.py", "4 failed, 22 passed in 1.00s", 1)
        + _process("tests/test_b.py", "5 failed, 18 passed in 1.00s", 1)
        + tail
    )


def _guard(
    tmp_path: Path, log_text: str, *, arm: dict | None = None, exit_status: int = 0
) -> None:
    """Run the promotion's gate check over a temporary log and manifest."""
    log = tmp_path / "gate.log"
    log.write_text(log_text, encoding="utf-8")
    lines = ["status: complete", f"tests: {PYTEST_COMMAND}"]
    if arm is not None:
        lines.insert(1, f"after_suite: {json.dumps(arm)}")
    manifest = tmp_path / "manifest.md"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    gate = {"log_path": str(log), "exit_status": exit_status, "command": PYTEST_COMMAND}
    record = {"manifest_path": str(manifest)}
    _require_gate_log_agrees("r-gate-summary", gate, record, verdict="passed")


def _arm(tmp_path: Path, *, exit_status: int = 0, **fields: object) -> dict:
    return {
        "log_path": str(tmp_path / "gate.log"),
        "exit_status": exit_status,
        "completed": True,
        **fields,
    }


def test_a_log_the_wrapper_closed_twice_is_accepted(tmp_path: Path) -> None:
    arm = _arm(tmp_path, failure_count=0, failure_ids=[])
    _guard(tmp_path, WRAPPER_CLOSED, arm=arm)


def test_the_last_run_is_the_summary_not_the_wrappers_closing_line() -> None:
    assert (
        review.pytest_summary_line(review.last_run_text(WRAPPER_CLOSED))
        == "61 passed in 39.18s"
    )
    assert review.pytest_summary_failure_total(WRAPPER_CLOSED) == 0


def test_a_log_with_no_summary_is_still_refused(tmp_path: Path) -> None:
    arm = _arm(tmp_path, exit_status=1, failure_count=0, failure_ids=[])
    with pytest.raises(CrewError) as refusal:
        _guard(tmp_path, NO_SUMMARY, arm=arm, exit_status=1)
    assert "reaches no pytest summary" in str(refusal.value)


def test_several_processes_into_one_capture_are_summed() -> None:
    assert (
        review.pytest_summary_failure_total(_multi_process(wrapper_closed=False)) == 9
    )


def test_several_processes_are_summed_under_the_wrappers_closing_line() -> None:
    assert review.pytest_summary_failure_total(_multi_process(wrapper_closed=True)) == 9


def test_two_attempts_at_one_suite_still_read_the_last() -> None:
    log = "4 failed, 22 passed in 1.00s\nEXIT=1\n1 failed, 25 passed in 1.00s\nEXIT=1\n"
    assert review.pytest_summary_failure_total(log) == 1
