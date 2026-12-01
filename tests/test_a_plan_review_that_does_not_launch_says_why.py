"""A plan review that does not launch says why and leaves nothing pending.

An auto-composed plan review that could not start left a run directory holding
a brief and a plan-review record and no report, which every reader takes for a
review still coming. Its dispatch record said ``lane-paused`` for a cause that
was an earlier review of the same plan still holding the review node, and
``crew review`` could print a created run while storing ``dispatched`` false.

Two states stop a plan review from launching while leaving that node held: an
earlier review of the plan has delivered and is requested for promotion, and a
finished review still holds its live pointer. In both, this file composes the
review and asserts that nothing is composed on disk, that the answer names the
cause rather than a paused lane, and that the text the command prints says no
run was created.

Negative control: at the base revision the compose composes its run directory
before the held node answers, and leaves it there with a brief and no report.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from click.testing import CliRunner

from reckon import cli
from reckon.crew import plan_review, promotion_requests, runs
from tests.test_review_plan_command import project as project  # noqa: PLC0414

PROJECT = "sample"
PLAN = "fixture"
SESSION = "coordinator"
EARLIER_REVIEW = "r-earlier-plan-review-of-fixture"


def _write_earlier_review(repo: Path, manifest: Path) -> None:
    """The live pointer an earlier review of the plan leaves while it holds."""
    node: dict[str, Any] = {
        "id": f"plan-review-of-{PLAN}",
        "plan": "",
        "section": "",
        "goal": f"review the content of plan {PLAN}",
        "time_budget": "20m",
        "write_paths": [],
    }
    pointer: dict[str, Any] = {
        "run_id": EARLIER_REVIEW,
        "project": PROJECT,
        "session": SESSION,
        "phase": "in-harness",
        "subject": "plan",
        "plan_slug": PLAN,
        "plan_path": str(repo / "docs" / "plans" / f"{PLAN}.html"),
        "repo": str(repo),
        "manifest_path": str(manifest),
        "node": node,
    }
    runs._write_json(runs.pointer_path(EARLIER_REVIEW), pointer)


def _delivered_manifest(tmp_path: Path) -> Path:
    """A manifest whose terminal status says the review's worker had ended."""
    path = tmp_path / "earlier-review.manifest.md"
    path.write_text(
        "node: plan-review-of-fixture\nstatus: complete\ncommits: none\n"
        "changed_paths: []\ntests: none\n",
        encoding="utf-8",
    )
    return path


def _request_promotion() -> None:
    request = promotion_requests.request_promotion(EARLIER_REVIEW, kind="review-self")
    assert request.get("phase") == promotion_requests.REQUESTED, request


def _review_root() -> Path:
    return plan_review.review_report_directory(PROJECT, PLAN, "unused").parent


def _run_directories() -> set[Path]:
    root = _review_root()
    if not root.exists():
        return set()
    return {path for path in root.iterdir() if path.is_dir()}


def _compose() -> dict[str, Any]:
    """Run the command a coordinator uses, and return what it printed."""
    result = CliRunner().invoke(
        cli.main,
        [
            "crew",
            "review",
            "--project",
            PROJECT,
            "--plan",
            PLAN,
            "--session",
            SESSION,
            "--rubric",
            "content",
        ],
    )
    assert result.stdout, "the command printed nothing"
    return json.loads(result.stdout)


def test_a_review_requested_for_promotion_stops_the_next_compose(
    project, tmp_path: Path
) -> None:
    """The earlier review holds the node until its promotion ends it."""
    _home, repo, _path = project
    _write_earlier_review(repo, _delivered_manifest(tmp_path))
    _request_promotion()
    before = _run_directories()

    printed = _compose()

    assert _run_directories() - before == set(), printed
    assert printed.get("error") != "lane-paused", printed
    assert printed.get("refused") is True, printed
    assert "promotion is requested" in printed["detail"], printed
    assert "not created" in printed["detail"], printed


def test_a_finished_review_holding_its_pointer_stops_the_next_compose(
    project, tmp_path: Path
) -> None:
    """A review whose worker has ended is no delivery while its pointer lives."""
    _home, repo, _path = project
    _write_earlier_review(repo, _delivered_manifest(tmp_path))
    before = _run_directories()

    printed = _compose()

    assert _run_directories() - before == set(), printed
    assert printed.get("error") != "lane-paused", printed
    assert printed.get("refused") is True, printed
    assert "has finished and still holds its live pointer" in printed["detail"], printed
    assert "not created" in printed["detail"], printed


def test_a_compose_that_did_not_launch_leaves_no_pending_record(
    project, tmp_path: Path
) -> None:
    """Nothing on disk reads as a review still coming after the answer."""
    _home, repo, _path = project
    _write_earlier_review(repo, _delivered_manifest(tmp_path))
    _request_promotion()

    _compose()

    pending = [path.name for path in _run_directories() if any(path.glob("brief.md"))]
    assert pending == [], pending
