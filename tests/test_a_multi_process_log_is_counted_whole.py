"""A gate log of several test processes is counted across every process.

A gate that runs two pytest processes into one capture prints one summary per
process. The arm repair read such a log per process and recorded the sum of
both, while the merge's check of the cited log read only the last summary, so
an honestly repaired arm was refused as a receipt copied from another: a nova
gate holding "4 failed, 22 passed" and "4 failed, 18 passed" was repaired to 8
failures and then refused because the log "names 4". Both now read the same
figure: the failures of every process the capture closes.
"""

from __future__ import annotations

from reckon.crew import promotion_evidence, review


def _process(name: str, summary: str, ids: list[str], rc: int, dashes: bool) -> str:
    failed = "".join(f"FAILED {test_id} - AssertionError\n" for test_id in ids)
    close = f"# ---- process exit: {name} rc={rc}" + (" ----" if dashes else "")
    return (
        f"# ---- process: {name} ----\n"
        "=========================== short test summary info ============================\n"
        f"{failed}{summary}\n{close}\n"
    )


def _log(dashes: bool) -> str:
    first = [f"tests/test_a.py::test_{n}" for n in range(4)]
    second = [f"tests/test_b.py::test_{n}" for n in range(4)]
    return (
        "# command: python -m pytest -q tests/test_a.py tests/test_b.py\n"
        + _process("tests/test_a.py", "4 failed, 22 passed in 1.00s", first, 1, dashes)
        + _process("tests/test_b.py", "4 failed, 18 passed in 1.00s", second, 1, dashes)
        + "EXIT=1\n"
    )


def test_every_process_summary_is_summed_with_a_dashed_header() -> None:
    assert review.pytest_summary_failure_total(_log(dashes=True)) == 8


def test_every_process_summary_is_summed_with_a_bare_header() -> None:
    assert review.pytest_summary_failure_total(_log(dashes=False)) == 8


def test_the_arm_repair_and_the_merge_check_read_one_count() -> None:
    log = _log(dashes=True)
    observed = review.arm_log_observation(log)
    assert len(observed["failure_ids"]) == 8
    arm = {
        "exit_status": 1,
        "failure_count": 8,
        "failure_ids": sorted(observed["failure_ids"]),
        "log_path": "/logs/merged.log",
    }
    assert promotion_evidence._receipt_mismatches(arm, "/logs/merged.log", log) == []


def test_a_process_that_stopped_without_a_summary_leaves_no_count() -> None:
    log = (
        "# ---- process: tests/test_a.py ----\n4 failed, 22 passed in 1.00s\n"
        "# ---- process exit: tests/test_a.py rc=1 ----\n"
        "# ---- process: tests/test_b.py ----\ncollecting ...\n"
        "# ---- process exit: tests/test_b.py rc=-9 ----\n"
        "EXIT=1\n"
    )
    assert review.pytest_summary_failure_total(log) is None


def test_two_attempts_at_one_suite_still_read_the_last() -> None:
    log = "4 failed, 22 passed in 1.00s\nEXIT=1\n1 failed, 25 passed in 1.00s\nEXIT=1\n"
    assert review.pytest_summary_failure_total(log) == 1
