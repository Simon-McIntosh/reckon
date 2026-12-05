"""A delivery no session follows still gets its review.

A run filed under a session with no follower can deliver committed work and stop
on its own blocker. Its manifest then reads ``blocked`` while naming the commits
the run delivered, and nothing composed a review of it: the reflex admitted only
a scoring run, so the dispatch refused it as "not awaiting review (blocked)", and
the station's review-request census raised a ``sweep-failed`` duty for it on
every pass, asking for a request no process was there to make.

Three facts are measured here through the same code the service and the command
run:

- one admission pass composes the review of such a delivery;
- ``crew review --run`` composes it too, whatever the blocked reading;
- neither pass raises a sweep-failed duty while the review is owed.

The negative control is this module against the base revision: the admission
pass composes no review, the command refuses, and the census raises the duty.
"""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import recovery, resumption, runs, stage_receipts
from reckon.crew import review as review_module
from reckon.crew.admission.review_sweep import ReviewSweep
from tests.test_scoring_dispatches_its_review import (
    CONFIG,
    _scoring_pointer,
    isolated_project,  # noqa: F401 - registers the fixture this module uses
)


@pytest.fixture()
def project(request):
    return request.getfixturevalue("isolated_project")


PROJECT = "sample"
# A run the admission service filed carries its session, which arms no follower.
SESSION = "admission-service"
RUN_ID = "r-blocked-delivery"


def _rev_parse(repo: Path, revision: str) -> str:
    completed = subprocess.run(
        ["git", "rev-parse", revision],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _delivered_blocked_under_no_follower(config_home: Path, repo: Path) -> dict:
    record = _scoring_pointer(config_home, repo, RUN_ID)
    record["session"] = SESSION
    record["repo"] = str(repo)
    record["base_sha"] = _rev_parse(repo, "HEAD")
    target = repo / "pkg" / f"{RUN_ID}.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "checkout", "-q", "-b", RUN_ID], cwd=repo, check=True)
    subprocess.run(["git", "add", str(target)], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-qm", "feat: delivered work"], cwd=repo, check=True
    )
    head = _rev_parse(repo, "HEAD")
    manifest = Path(record["manifest_path"])
    manifest.write_text(
        f'node: {RUN_ID}\nstatus: blocked\nblockers: "the worker stopped on its '
        f'blocker"\ncommits: ["{head}"]\n',
        encoding="utf-8",
    )
    runs._write_json(runs.pointer_path(RUN_ID), record)
    return record


def _note_delivery_long_ago(run_id: str) -> None:
    """Record the delivery past the review-request deadline.

    The receipt is written with the receipt clock held 601 seconds in the past,
    so the census reads a 601-second-old delivery without the case depending on
    the wall clock.
    """
    moment = datetime.now(tz=UTC) - timedelta(seconds=601)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(stage_receipts, "datetime", Clock)
        stage_receipts.note_delivery(
            {"run_id": run_id, "to_state": "completed_unpromoted"}
        )


def _stub_launcher(*_args, **_kwargs) -> int:
    return os.getpid()


def _admission_pass(project: str) -> dict:
    return recovery.recover(
        project=project,
        config=CONFIG,
        launcher=_stub_launcher,
        dispatch_reviews=True,
        any_session=True,
    )


def test_one_admission_pass_reviews_a_followerless_delivery(
    project: tuple[Path, Path],
) -> None:
    config_home, repo = project
    _delivered_blocked_under_no_follower(config_home, repo)
    sweep = ReviewSweep(projects=lambda: [PROJECT], sweep=_admission_pass)

    dispatched = sweep.sweep_once()

    assert len(dispatched) == 1, dispatched
    assert sweep.sweep_once() == [], "a second pass composes no second review"


def test_crew_review_run_composes_a_blocked_delivery(
    project: tuple[Path, Path],
) -> None:
    config_home, repo = project
    _delivered_blocked_under_no_follower(config_home, repo)

    report = review_module.compose_run_review(
        RUN_ID, config=CONFIG, launcher=_stub_launcher
    )

    assert report["dispatched"] is True, report
    assert not report.get("refused"), report


def test_a_followerless_delivery_raises_no_sweep_failed_duty(
    project: tuple[Path, Path],
) -> None:
    config_home, repo = project
    _delivered_blocked_under_no_follower(config_home, repo)
    _note_delivery_long_ago(RUN_ID)

    report = resumption.sweep(
        PROJECT,
        session=SESSION,
        config=CONFIG,
        launcher=_stub_launcher,
        writer={"kind": "follower", "session": SESSION},
    )

    assert report["reviews"].get("failed") in (None, []), report["reviews"]
    assert not report.get("review_requests", {}).get("obligations"), report.get(
        "review_requests"
    )


def test_a_composed_review_raises_no_sweep_failed_duty_either(
    project: tuple[Path, Path],
) -> None:
    """The command's request answers the census the same way a sweep's does."""
    config_home, repo = project
    _delivered_blocked_under_no_follower(config_home, repo)
    _note_delivery_long_ago(RUN_ID)
    review_module.compose_run_review(RUN_ID, config=CONFIG, launcher=_stub_launcher)

    report = resumption.sweep(
        PROJECT,
        session=SESSION,
        config=CONFIG,
        launcher=_stub_launcher,
        writer={"kind": "follower", "session": SESSION},
    )

    assert report["reviews"].get("failed") in (None, []), report["reviews"]
    assert not report.get("review_requests", {}).get("obligations"), report.get(
        "review_requests"
    )
