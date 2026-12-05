"""An automatic filing never queues a section a run has already attempted.

The admission service files whole plans on its own clock, and its release
stage files the plan a stranded wait points at. Neither is a coordinator's
decision, so neither may re-queue a section some run already built or was
stopped from building: a section still declared implementable after its run
landed, or whose run a coordinator stopped or discarded, is left for a
coordinator to dispatch again. A coordinator's own whole-plan dispatch keeps
the declaration as its authority and queues such a section.
"""

from __future__ import annotations

from pathlib import Path

from reckon.crew import dispatch_batch, runs
from tests.test_a_landed_section_is_not_queued_again import (  # noqa: F401
    PLAN,
    PROJECT,
    SESSION,
    _complete,
    _config_for,
    _queue_section,
    _retire_documents,
    repository,
)


def _plan_rows(repository: Path, *, automatic: bool) -> dict[str, dict]:  # noqa: F811
    result = dispatch_batch.queue_plan(
        PROJECT,
        PLAN,
        session=SESSION,
        config_for=_config_for,
        repo_root=repository,
        dry_run=True,
        automatic=automatic,
    )
    return {row["section"]: row for row in result["results"]}


def test_an_automatic_filing_leaves_a_landed_and_a_stopped_section_alone(
    repository: Path,  # noqa: F811 - the shared fixture, imported by name
) -> None:
    landed = _queue_section(repository, "s1")
    _complete(repository, landed, "the work landed")
    stopped = _queue_section(repository, "s2")
    pointer = runs.read_pointer(stopped)
    pointer["phase"] = "stopped"
    runs._write_json(runs.pointer_path(stopped), pointer)
    _retire_documents(repository)

    automatic = _plan_rows(repository, automatic=True)
    assert automatic["s1"]["status"] == "skipped", automatic
    assert landed in str(automatic["s1"].get("reason") or ""), automatic
    assert automatic["s2"]["status"] == "skipped", automatic
    assert stopped in str(automatic["s2"].get("reason") or ""), automatic

    # Positive control: a coordinator's dispatch reads the same two sections as
    # open work, so the skip above is the automatic filing's rule, not a plan
    # whose sections cannot be queued at all.
    explicit = _plan_rows(repository, automatic=False)
    assert explicit["s1"]["status"] == "would-queue", explicit
    assert explicit["s2"]["status"] == "would-queue", explicit
