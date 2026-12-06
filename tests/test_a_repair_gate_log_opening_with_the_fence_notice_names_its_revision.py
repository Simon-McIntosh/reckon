"""A repair gate log whose job opened with the fence notice still names its revision.

A job run on a compute node writes the fence's notice before the task runs, so
the captured log opens with that line and the revision header is the second.
The repair gate read only the first non-blank line and refused the log as
naming no repaired revision, although its header named it.
"""

from __future__ import annotations

import json

import pytest

from reckon.crew import runs
from tests.test_a_merge_repair_gate_judges_added_failures import (
    _gate,
    _pytest_log,
    repair,  # noqa: F401
)

FENCE_NOTICE = (
    "fence: temp directory /tmp/reckon-crew-scratch/r-fixture is absent on "
    "node-1.example.invalid; the task's own empty temp directory stands in for it"
)


def _green_pointer(repair, revision):  # noqa: F811
    head_log = repair.tmp / "head-gate.log"
    head_log.write_text(
        FENCE_NOTICE + "\n" + _pytest_log(revision, [], command="git diff --check")
    )
    repair.manifest.write_text(
        "status: complete\ntests: git diff --check\n"
        f"test_logs: {json.dumps([str(head_log)])}\n"
    )
    return {"manifest_path": str(repair.manifest), "repo": str(repair.repository)}


def test_a_log_opening_with_the_fence_notice_names_the_repaired_revision(
    repair,  # noqa: F811
) -> None:
    _gate(repair, _green_pointer(repair, repair.head))


def test_a_log_naming_another_revision_after_the_notice_is_still_refused(
    repair,  # noqa: F811
) -> None:
    with pytest.raises(runs.CrewError) as refused:
        _gate(repair, _green_pointer(repair, repair.base))

    assert "must name repaired revision" in str(refused.value)
