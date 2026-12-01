"""A stored plan review with unanswered findings reaches the plan's coordinator.

A plan review composed by the station carries no session. The obligations list
gave a plan review only to the session that composed it, so such a review was
read by nobody: a coordinating session sat idle while four would-change
findings on the plan it was building went unanswered.

These cases hold the review to the coordinator of its plan instead. A plan
coordinated by a session through its queued request, with a review composed
with no session and two unanswered findings, raises one duty on that session
naming the answer command; the coordinator's follower payload carries one row
for it; a different session's obligations carry nothing; and the duty is gone
once both findings are answered.

The negative control runs this module at the unchanged base revision: the
review reaches no session and the coordinator's obligations carry nothing.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from reckon.crew import obligation_snapshot, obligations, plan_coordinator, plan_review

PROJECT = "s70-fixture"
PLAN = "stored-review-plan"
SESSION = "coordinating-session"
OTHER_SESSION = "another-session"
RUN_ID = "r-s70-queued"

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
                "node": {"id": "s70-node", "plan": PLAN},
                "plan": PLAN,
                "dispatched_at": "2026-11-30T23:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    return {"home": home, "repo": repo}


def _store_review() -> Path:
    """A plan review composed with no session, carrying two unanswered findings."""
    return plan_review.store_plan_review(
        {
            "project": PROJECT,
            "plan_slug": PLAN,
            "plan_version": 1,
            "rubric": "plan_review",
            "dispatched_at": "2026-11-30T23:10:00+00:00",
            "timestamp": "2026-11-30T23:10:00+00:00",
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
    """The fixture's premise: S coordinates the plan through its queued request."""
    resolved = plan_coordinator.resolve_plan_coordinators(PROJECT)
    assert resolved["plans"][PLAN]["coordinator"] == SESSION
    assert resolved["plans"][PLAN]["tier"] == plan_coordinator.TIER_COORDINATOR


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
