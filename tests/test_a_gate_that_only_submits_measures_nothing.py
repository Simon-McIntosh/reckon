"""A gate that only submits a batch job measures nothing, and says so.

``sbatch`` without ``--wait`` returns 0 once the scheduler queues the job, so a
gate command built on it reports the submission rather than the tests. The
merged-head replay must not read that 0 as a pass, and must not queue another
job each time it replays. The manifest check names the fault while the worker
still holds a turn, with the same words promotion uses.

The same file covers the other half of the defect report: a suite arm written
as a one-line YAML flow mapping, unquoted keys and all, is the record the
worker meant and is read as one rather than as a prose arm.
"""

from __future__ import annotations

import pytest

from reckon.crew import manifest_faults, reports, review_landing, runs
from tests.test_the_lander_leaves_a_red_run_to_its_coordinator import RUN
from tests.test_the_lander_leaves_a_red_run_to_its_coordinator import (
    delivery as _fixture,
)

delivery = _fixture

SUBMITS = "sbatch --partition=rigel --time=08:00:00 /abs/logs/payload.sh"


@pytest.mark.parametrize(
    "command",
    [
        SUBMITS,
        "env FOO=1 sbatch payload.sh",
        "cd logs && sbatch payload.sh",
        "sh -c 'sbatch --partition=rigel payload.sh'",
        "timeout 60 /usr/bin/sbatch payload.sh",
    ],
)
def test_a_submission_that_returns_at_once_is_found(command: str) -> None:
    assert manifest_faults.detached_submission(command), command


@pytest.mark.parametrize(
    "command",
    [
        "sbatch --wait --partition=rigel payload.sh",
        "sbatch -W payload.sh",
        "srun --partition=all_debug bash payload.sh",
        "bash /abs/logs/payload.sh",
        ".venv/bin/python -m pytest tests/test_a.py",
        "echo sbatch",
        "sh -c 'unbalanced",
    ],
)
def test_a_blocking_or_unrelated_command_is_not_flagged(command: str) -> None:
    assert manifest_faults.detached_submission(command) == "", command


def test_the_manifest_rules_refuse_a_submitting_gate() -> None:
    faults = manifest_faults.manifest_faults({"tests": SUBMITS})

    reasons = [fault.reason for fault in faults if fault.field == "tests"]
    assert any("--wait" in reason for reason in reasons), reasons


def test_the_merged_head_replay_does_not_run_a_submission(
    delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reckon.crew import landing_measure

    def refuse(*args, **kwargs):
        raise AssertionError("a submitting gate must not be run at the merge")

    monkeypatch.setattr(landing_measure, "_arm", refuse)
    monkeypatch.setattr(landing_measure, "_partition_runner", refuse)

    report = review_landing.replay_candidate(
        runs.read_pointer(RUN), str(delivery["head"]), {"command": SUBMITS}
    )

    assert report["integrated_verdict"] == "unmeasured", report
    assert report["ok"] is False, report
    assert review_landing.gate_report_refusal(report), report
    assert "--wait" in str(report["reason"]), report
    assert landing_measure.unmeasured_guard(str(report["reason"])) is True, report


FLOW_ARM = (
    "{revision: c16c9c9ceaa8bb628ad861d8292a4143762247c9, "
    'command: "bash payload.sh", exit_status: 1, '
    'log_path: "/abs/logs/base.txt", completed: true, failure_count: 1, '
    'failure_ids: ["tests/test_a.py::test_b"]}'
)


def test_a_flow_style_suite_arm_is_read_as_its_record() -> None:
    text = (
        "status: complete\n"
        "commits: [0123456789abcdef0123456789abcdef01234567]\n"
        "tests: bash payload.sh\n"
        f"baseline_suite: {FLOW_ARM}\n"
        f"after_suite: {FLOW_ARM}\n"
    )

    manifest = reports.parse_manifest(text)

    for name in ("baseline_suite", "after_suite"):
        arm = manifest[name]
        assert isinstance(arm, dict), (name, arm)
        assert arm["revision"] == "c16c9c9ceaa8bb628ad861d8292a4143762247c9"
        assert arm["exit_status"] == 1
        assert arm["completed"] is True
        assert arm["failure_count"] == 1
        assert arm["failure_ids"] == ["tests/test_a.py::test_b"]
        assert arm["log_path"] == "/abs/logs/base.txt"


def test_a_digit_only_revision_in_a_flow_arm_stays_text() -> None:
    observation = reports._parse_suite_observation(
        "{revision: 1234567, exit_status: 0, completed: false}"
    )

    assert isinstance(observation, dict), observation
    assert observation["revision"] == "1234567"
    assert observation["exit_status"] == 0
    assert observation["completed"] is False


def test_a_prose_arm_is_still_prose() -> None:
    value = "base arm at c16c9c9c: 17 failed, EXIT=1, log logs/base.log"

    assert reports._parse_suite_observation(value) == value
