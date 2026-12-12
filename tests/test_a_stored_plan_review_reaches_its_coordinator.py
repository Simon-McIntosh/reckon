"""Unanswered stored plan reviews reach their plan's current coordinator.

A sessionless review with two findings raises one duty naming the answer
command. The coordinator's follower carries it, other sessions do not, and
answering both findings clears it. A dispatch inside the coordinator window
establishes ownership; the same dispatch outside that window does not.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import obligation_snapshot, obligations, plan_coordinator, plan_review

PROJECT = "stored-review-fixture"
PLAN = "stored-review-plan"
SESSION = "coordinating-session"
OTHER_SESSION = "another-session"
RUN_ID = "r-queued-review"

_PLAN_HTML = """<html><head>
<meta name="docs-project" content="{project}">
<meta name="plan-slug" content="{slug}">
<meta name="plan-status" content="active">
<meta name="plan-version" content="1">
<meta name="plan-section-declarations" content='{{"s1": "implementable"}}'>
</head><body><h2 id="s1">Section one</h2><p>Work lives here.</p></body></html>
"""


@pytest.fixture()
def fleet(
    isolated_reckon_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Path]:
    """A mounted project with a plan and one queued request of the coordinator."""
    home = isolated_reckon_home
    repo = tmp_path / "repo"
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / "docs" / "plans" / f"{PLAN}.html").write_text(
        _PLAN_HTML.format(project=PROJECT, slug=PLAN), encoding="utf-8"
    )
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "fixture",
        ],
        check=True,
        capture_output=True,
    )
    mounts = home / "mounts.json"
    mounts.write_text(json.dumps({PROJECT: str(repo / "docs")}), encoding="utf-8")
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(mounts))

    live = home / "crew" / "live"
    live.mkdir(parents=True)
    (live / f"{RUN_ID}.json").write_text(
        json.dumps(
            {
                "run_id": RUN_ID,
                "project": PROJECT,
                "session": SESSION,
                "phase": "queued",
                "node": {"id": "queued-implementation", "plan": PLAN},
                "plan": PLAN,
                "dispatched_at": datetime.now(UTC).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    return {"home": home, "repo": repo}


def _store_review() -> Path:
    """A plan review composed with no session, carrying two unanswered findings."""
    now = datetime.now(UTC).isoformat()
    return plan_review.store_plan_review(
        {
            "project": PROJECT,
            "plan_slug": PLAN,
            "plan_version": 1,
            "rubric": "plan_review",
            "dispatched_at": now,
            "timestamp": now,
            "findings": [
                {"id": "f1", "type": "wiring", "severity": "would-change"},
                {"id": "f2", "type": "wiring", "severity": "would-change"},
            ],
            "responses": {},
            "section_digests": {"s1": "digest-s1", "_document": "digest-doc"},
        }
    )


def _duties(session: str) -> list[dict]:
    return [
        row
        for row in obligations.obligations(PROJECT, session)["obligations"]
        if row["kind"] == obligations.PLAN_REVIEW_UNANSWERED_KIND
    ]


def test_the_queued_request_names_the_plan_coordinator(fleet):
    """The queued request establishes the plan's coordinator."""
    resolved = plan_coordinator.resolve_plan_coordinators(PROJECT)
    assert resolved["plans"][PLAN]["coordinator"] == SESSION
    assert resolved["plans"][PLAN]["tier"] == plan_coordinator.TIER_COORDINATOR


def test_the_queued_request_expires_outside_the_coordinator_window(fleet):
    pointer = fleet["home"] / "crew" / "live" / f"{RUN_ID}.json"
    dispatched = datetime.fromisoformat(
        json.loads(pointer.read_text())["dispatched_at"]
    )
    resolved = plan_coordinator.resolve_plan_coordinators(
        PROJECT,
        now=dispatched
        + timedelta(
            seconds=plan_coordinator.parse_duration(
                plan_coordinator.DEFAULT_COORDINATOR_WINDOW
            )
            + 1
        ),
    )
    assert resolved["plans"][PLAN]["coordinator"] is None
    assert resolved["plans"][PLAN]["tier"] == plan_coordinator.TIER_UNOWNED


def test_the_stored_review_reaches_its_coordinator(fleet):
    _store_review()

    duties = _duties(SESSION)
    assert len(duties) == 1, duties
    duty = duties[0]
    assert duty["plan"] == PLAN
    assert duty["unanswered_count"] == 2
    assert sorted(duty["finding_ids"]) == ["f1", "f2"]
    assert "reckon crew review" in duty["next_command"]
    assert "--answer" in duty["next_command"]

    other = _duties(OTHER_SESSION)
    assert other == []


def test_the_follower_payload_carries_one_row_for_it(fleet):
    _store_review()

    state = obligation_snapshot.fleet_state(PROJECT)
    payload = obligation_snapshot.payload_for(state, SESSION)
    rows = [
        row
        for row in payload["obligations"]
        if row["kind"] == obligations.PLAN_REVIEW_UNANSWERED_KIND
    ]
    assert len(rows) == 1, rows
    assert rows[0]["plan"] == PLAN
    assert rows[0]["unanswered_count"] == 2

    other = obligation_snapshot.payload_for(state, OTHER_SESSION)
    assert [
        row
        for row in other["obligations"]
        if row["kind"] == obligations.PLAN_REVIEW_UNANSWERED_KIND
    ] == []


def test_the_duty_is_gone_once_every_finding_is_answered(fleet):
    path = _store_review()
    record = json.loads(path.read_text(encoding="utf-8"))

    plan_review.record_response(
        record, "f1", action="declined", reason="out of scope for this plan", by=SESSION
    )
    refreshed = json.loads(path.read_text(encoding="utf-8"))
    assert len(_duties(SESSION)) == 1

    plan_review.record_response(
        refreshed,
        "f2",
        action="declined",
        reason="out of scope for this plan",
        by=SESSION,
    )
    assert _duties(SESSION) == []
