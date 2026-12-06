"""One admission pass reads each waited plan once across its two waits stages.

A pass advances waiting requests twice: at its release tick, and again in
selection after the queue fills. Each advance read every waited plan's
readiness and queue answer afresh, so a pass paid for the same reads twice.
Measured on 3 December: the release and wait stages took 74-136 s and 71-92 s
of every five-to-eight-minute pass while the local lane sat at two runs of
twelve. Inside one pass the two advances now share their reads, so the idle
upstream's plan is filed once; outside a pass each advance still reads afresh.
"""

from __future__ import annotations

from pathlib import Path

from reckon.crew import dispatch_batch, queue_admission
from reckon.crew.admission import release
from tests.test_a_waits_pass_files_each_upstream_once import _counting
from tests.test_an_idle_wait_queues_its_upstream import (  # noqa: F401
    UPSTREAM_PLAN,
    WAITER_PLAN,
    _age,
    _config,
    _declare_waits,
    _live,
    _queue_waiter,
    project_config,
    repository,
)


def _idle_waiter(root: Path, configuration: dict) -> None:
    _declare_waits(root, WAITER_PLAN, {"s1": [f"{UPSTREAM_PLAN}#s1"]})
    _queue_waiter(root)
    _age("r-waiter")
    # The upstream's review is owed, so it cannot be queued and the wait stays
    # idle: each advance reaches the filing.
    configuration["config"] = _config({"plan_review_gate": "enforce"})


def test_two_advances_in_one_pass_file_the_upstream_once(
    repository: Path,  # noqa: F811 - the imported fixture
    project_config: dict,  # noqa: F811 - the imported fixture
    monkeypatch,
) -> None:
    _idle_waiter(repository, project_config)
    filings = _counting(monkeypatch, dispatch_batch, "queue_plan")

    with release.shared_pass_reads():
        queue_admission.advance_waiting_requests(_live())
        queue_admission.advance_waiting_requests(_live())

    assert filings.count(UPSTREAM_PLAN) == 1, filings


def test_advances_outside_a_pass_each_read_afresh(
    repository: Path,  # noqa: F811 - the imported fixture
    project_config: dict,  # noqa: F811 - the imported fixture
    monkeypatch,
) -> None:
    _idle_waiter(repository, project_config)
    filings = _counting(monkeypatch, dispatch_batch, "queue_plan")

    queue_admission.advance_waiting_requests(_live())
    queue_admission.advance_waiting_requests(_live())

    assert filings.count(UPSTREAM_PLAN) == 2, filings
