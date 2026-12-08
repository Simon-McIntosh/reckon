"""A gate that cannot start in the landing tree is unmeasured, not failed.

The lander re-runs a run's recorded gate command in its own synced checkout of
the repository. That command sometimes cannot start at all: the scheduler
refuses a script the tree does not hold, a launcher reports a file the tree
lacks, or the test runner rejects the command's own arguments. Nothing ran, so
the exit status says nothing about the code. Reading it as a failed gate sends
a coordinator, or the worker, to repair a delivery whose command could not run.

These cases drive the landing pass itself, with the suite runner stubbed, so
nothing here runs a suite, reads the operator's fleet, or merges anything. Each
repository, store and live pointer resolves inside a temporary configuration
home.
"""

from __future__ import annotations

import subprocess

import pytest

from reckon.crew import obligations, queue_landing, review_landing, runs
from tests.test_the_lander_leaves_a_red_run_to_its_coordinator import (
    PROJECT,
    RUN,
    SESSION,
    _accept,
)
from tests.test_the_lander_leaves_a_red_run_to_its_coordinator import (
    delivery as _fixture,
)

delivery = _fixture

SBATCH_LINE = "sbatch: error: Unable to open file gate_arm.sh"
MISSING_FILE_LINE = "bash: missing.sh: No such file or directory"
USAGE_LINE = "ERROR: usage: python -m pytest [options] [file_or_dir] [...]"
COLLECTION_ERROR = (
    "ERROR tests/test_alpha.py::test_real - ImportError: cannot import name 'x'"
)
COLLECTION_ID = "tests/test_alpha.py::test_real"


def _completed(argv, code: int, output: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(argv, code, output, "")


def _recorded_gate(monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    """Give the delivered run the gate command its landing re-runs."""

    def mutation(pointer):
        pointer["suite_command"] = command
        return pointer

    runs._mutate_pointer(RUN, mutation)


def _stub(
    monkeypatch: pytest.MonkeyPatch,
    *,
    code: int,
    output: str,
    head_failure: str = "",
) -> list[dict]:
    """A runner answering the suite arms in the order the measure takes them.

    The base arm runs first and the head arm second; the candidate checkout
    is the base checkout in this fixture, so the arm's tree cannot tell them
    apart. ``head_failure`` makes the head arm report one failing id, so a
    delivery that genuinely ran red is still read rather than classified as
    unmeasured.
    """
    calls: list[dict] = []
    state = {"arm": 0, "narrowed": 0}

    def run(argv, *, cwd=None, capture_output=True, text=True, **_ignored):
        calls.append({"argv": list(argv), "cwd": str(cwd)})
        narrowed = next((token for token in argv if "::" in token), "")
        if narrowed:
            # A confirmation re-runs one id, base then head for each repeat.
            head_arm = state["narrowed"] % 2 == 1
            state["narrowed"] += 1
            failed = bool(head_failure) and narrowed == head_failure and head_arm
            return _completed(
                argv,
                1 if failed else 0,
                f"FAILED {narrowed} - AssertionError\n" if failed else "1 passed\n",
            )
        arm = state["arm"]
        state["arm"] += 1
        if arm == 0:
            return _completed(argv, 0, "3 passed\n")
        if arm > 1:
            # A population arm, extended with the files it reads.
            return _completed(argv, 0, "1 passed\n")
        if head_failure:
            return _completed(argv, 1, f"FAILED {head_failure} - AssertionError\n")
        return _completed(argv, code, output)

    monkeypatch.setattr(queue_landing.landing_measure, "_RUN", run)
    return calls


def _refusal(delivery: dict):
    _accept(base=str(delivery["base"]), head=str(delivery["head"]))
    result = queue_landing.land_once()
    assert result["landed"] == [], result
    assert len(result["obligations"]) == 1, result
    return result


def _obligation_row():
    duties = obligations.obligations(PROJECT, SESSION)["obligations"]
    return next(item for item in duties if item["run_id"] == RUN)


def test_a_scheduler_refusing_its_script_is_unmeasured(
    delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sbatch cannot open a helper written beside the run, not in the tree."""
    command = "sbatch gate_arm.sh base"
    _recorded_gate(monkeypatch, command)
    _stub(monkeypatch, code=1, output=f"{SBATCH_LINE}\n")

    result = _refusal(delivery)

    guard = result["obligations"][0]["guard"]
    assert guard.startswith("landing measure unmeasured:"), guard
    assert SBATCH_LINE in guard, guard
    assert command in guard, guard
    assert "ran and exited" not in guard, guard
    landing = runs.read_pointer(RUN)["admission_landing"]
    assert landing["status"] == "refused", landing
    assert SBATCH_LINE in landing["guard"], landing

    row = _obligation_row()
    reason = str(row.get("reason") or "")
    assert "could not start" in reason, row
    assert "Repair and remeasure" not in reason, row
    next_command = str(row.get("next_command") or "")
    assert "declare-gate" in next_command, row
    assert command in next_command, row
    assert "Repair and remeasure" not in str(row.get("reason") or ""), row
    assert "Repair and remeasure" not in next_command, row


def test_a_launcher_reporting_a_missing_file_is_unmeasured(
    delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``bash missing.sh`` exits 127 naming the file it could not open."""
    _recorded_gate(monkeypatch, "bash missing.sh")
    _stub(monkeypatch, code=127, output=f"{MISSING_FILE_LINE}\n")

    result = _refusal(delivery)

    guard = result["obligations"][0]["guard"]
    assert guard.startswith("landing measure unmeasured:"), guard
    assert MISSING_FILE_LINE in guard, guard
    assert "bash missing.sh" in guard, guard


def test_a_pytest_usage_error_holds_the_landing(
    delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner rejects the command's own arguments and collects nothing."""
    _recorded_gate(monkeypatch, "python -m pytest --no-such-flag tests/test_alpha.py")
    _stub(monkeypatch, code=4, output=f"{USAGE_LINE}\n")

    result = _refusal(delivery)

    guard = result["obligations"][0]["guard"]
    assert guard.startswith("landing measure unmeasured:"), guard
    assert USAGE_LINE in guard, guard
    assert "ran and exited" not in guard, guard


def test_a_gate_that_ran_and_failed_is_still_refused(
    delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real added failure at the head is the delivery's, not the command's."""
    failure = "tests/test_alpha.py::test_added_by_the_delivery"
    _stub(monkeypatch, code=1, output="", head_failure=failure)

    result = _refusal(delivery)

    guard = result["obligations"][0]["guard"]
    assert "unmeasured" not in guard, guard
    assert guard.startswith("added suite regression:"), guard
    assert failure in guard, guard


def test_a_collection_error_without_a_failed_id_is_still_refused(
    delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An arm that started and errored on import is read, not unmeasured."""
    _stub(
        monkeypatch,
        code=2,
        output=f"{COLLECTION_ERROR}\n1 error in 0.10s\n",
        head_failure=COLLECTION_ID,
    )

    result = _refusal(delivery)

    guard = result["obligations"][0]["guard"]
    assert guard.startswith("added suite regression:"), guard
    assert COLLECTION_ID in guard, guard
    assert "unmeasured" not in guard, guard


def test_an_arm_that_collected_nothing_still_proceeds(
    delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit 5 saying no tests ran is a tree holding none of them, not a defect."""
    _stub(monkeypatch, code=5, output="no tests ran in 0.01s\n")
    _accept(base=str(delivery["base"]), head=str(delivery["head"]))
    monkeypatch.setattr(queue_landing, "_land", lambda run_id: (True, ""))

    result = queue_landing.land_once()

    assert result["landed"] == [RUN], result
    assert result["obligations"] == [], result


def test_the_merged_head_gate_that_cannot_start_is_unmeasured(
    delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate re-run at the merge reports unmeasured and names the command."""
    from reckon.crew import landing_measure

    command = "sbatch --wait gate_arm.sh"

    class _Runner:
        partitioned = True

    monkeypatch.setattr(
        landing_measure, "_partition_runner", lambda *args, **kwargs: _Runner()
    )
    monkeypatch.setattr(
        landing_measure,
        "_arm",
        lambda *args, **kwargs: landing_measure.Arm(
            (command,), 1, (), "gate.log", unmeasured_reason=SBATCH_LINE
        ),
    )

    report = review_landing.replay_candidate(
        {
            **runs.read_pointer(RUN),
            "gate_declaration": {"command": command},
        },
        str(delivery["head"]),
        {"command": command},
    )

    assert report["integrated_verdict"] == "unmeasured", report
    assert SBATCH_LINE in str(report["reason"]), report
    assert command in str(report["reason"]), report

    review_landing.record_refusal(
        runs.read_pointer(RUN),
        str(delivery["head"]),
        str(report["reason"]),
        command=command,
    )
    pointer = runs.read_pointer(RUN)
    remedy = review_landing.landing_measure.unmeasured_guard(
        pointer["admission_landing"]["guard"]
    )
    assert remedy is True, pointer["admission_landing"]
