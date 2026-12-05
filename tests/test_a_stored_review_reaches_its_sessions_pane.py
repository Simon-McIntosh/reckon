"""A stored review duty reaches its coordinator even on a silent run stream."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from datetime import UTC, datetime, timedelta

import pytest

from reckon import crew_follow_commands as follow
from reckon.crew import (
    harness_sessions,
    obligation_snapshot,
    obligations,
    plan_review,
    runs,
    ticker,
)
from reckon.crew.station_store import StationStore
from reckon.crew.station_subscriber import StationSubscriber

PROJECT = "review-pane"
PLAN = "a-held-plan"
SESSION = "coordinator"
OTHER = "onlooker"
FINDINGS = ("reuse-owner", "measure-refusal", "answer-routing")


@pytest.fixture()
def fleet(isolated_reckon_home, tmp_path, monkeypatch):
    directory = harness_sessions.sessions_dir()
    directory.mkdir(parents=True)
    (directory / "coordinator.json").write_text(
        json.dumps({"sessionId": SESSION, "pid": os.getpid()})
    )
    repo = tmp_path / "repo"
    plans = repo / "docs" / "plans"
    plans.mkdir(parents=True)
    (plans / f"{PLAN}.html").write_text(
        '<html><head><meta name="docs-project" content="review-pane">'
        '<meta name="plan-slug" content="a-held-plan">'
        '<meta name="plan-status" content="active">'
        '<meta name="plan-version" content="1">'
        '<meta name="plan-section-declarations" '
        'content=\'{"work": "implementable"}\'>'
        '</head><body><h2 id="work">Work</h2><p>Deliver it.</p></body></html>'
    )
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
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
    )
    mounts = isolated_reckon_home / "mounts.json"
    mounts.write_text(json.dumps({PROJECT: str(repo / "docs")}))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(mounts))
    for name in ("first", "second"):
        path = runs.pointer_path(f"r-{name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "run_id": f"r-{name}",
                    "project": PROJECT,
                    "session": SESSION,
                    "phase": "held",
                    "plan": PLAN,
                    "node": {"id": name, "plan": PLAN, "section": "work"},
                    "dispatched_at": datetime.now(tz=UTC).isoformat(),
                    "queue_hold": {
                        "reason": "plan-review-owed",
                        "automatic": True,
                        "prior_phase": "queued",
                        "started_at": datetime.now(tz=UTC).isoformat(),
                    },
                }
            )
        )
    monkeypatch.setattr(runs, "producer_live", lambda *_: False)
    monkeypatch.setattr(runs, "watch_producer_identity", lambda *_: {})
    monkeypatch.setattr(follow, "_logged_producer_stop", lambda *_: None)
    monkeypatch.setattr(follow, "_stdout_has_reader", lambda *_a, **_kw: True)
    return tmp_path


def _store_review(*, now=None):
    return plan_review.store_plan_review(
        {
            "project": PROJECT,
            "plan_slug": PLAN,
            "plan_version": 1,
            "rubric": "plan_review",
            "review_run_id": "r-content-review",
            "session": "",
            "timestamp": (datetime.now(tz=UTC) if now is None else now).isoformat(),
            "findings": [
                {"id": key, "type": "wiring", "severity": "would-change"}
                for key in FINDINGS
            ],
            "responses": {},
            "section_digests": {"work": "work-digest"},
        }
    )


def _publish(*, now=None):
    state = obligation_snapshot.fleet_state(PROJECT, now=now)
    for session in (SESSION, OTHER):
        payload = obligation_snapshot.payload_for(state, session)
        obligations.schedule_obligation_nudge(payload, now=state.now)
        obligation_snapshot.write_snapshot(PROJECT, session, payload)
    return state


@pytest.mark.parametrize("station", [False, True], ids=["stream", "subscriber"])
@pytest.mark.parametrize("session", [SESSION, OTHER])
def test_a_stored_review_draws_and_repeats_only_on_its_sessions_pane(
    fleet,
    monkeypatch,
    session,
    station,
):
    """Store once, nudge after grace, and deliver both only to the owing pane."""
    now = [0.0]
    origin = datetime.now(tz=UTC)
    stop = threading.Event()
    stored = []
    _publish(now=origin)
    subscriber = None
    store = None
    if station:
        store = StationStore(fleet / "runtime")
        subscriber = StationSubscriber(
            store, PROJECT, session=session, clock=lambda: now[0]
        )

    def sleeper(_interval):
        now[0] += 30.0
        if now[0] == 30.0:
            stored.append(_store_review(now=origin + timedelta(seconds=now[0])))
            state = _publish(now=origin + timedelta(seconds=now[0]))
            duty = state.plan_review_findings[SESSION]
            assert len(duty) == 1 and duty[0]["unanswered_count"] == 3
            assert OTHER not in state.plan_review_findings
        if now[0] == 600.0 and session == SESSION:
            assert (
                follow._StoredReviewNotices(
                    PROJECT, SESSION, clock=lambda: now[0]
                ).poll()
                == []
            )
        if now[0] == 900.0:
            for key in FINDINGS:
                record = json.loads(stored[0].read_text())
                plan_review.record_response(
                    record,
                    key,
                    action="declined",
                    reason="covered by existing work",
                    by=SESSION,
                )
        _publish(now=origin + timedelta(seconds=now[0]))
        if now[0] >= 1590.0:
            stop.set()

    try:
        events = list(
            follow._follow_watch_lines(
                PROJECT,
                session=session,
                sleeper=sleeper,
                stop=stop,
                sweep=None,
                clock=lambda: now[0],
                subscriber=subscriber,
            )
        )
    finally:
        if store is not None:
            store.close()
    notices = [row for row in events if row.get("event") == "plan-review-unanswered"]
    nudges = [row for row in events if row.get("event") == "obligation-nudge"]
    expected = 1 if session == SESSION else 0
    assert len(notices) == expected, notices
    if session == OTHER:
        assert nudges == [], nudges
        return
    assert [row["noticed_at"] for row in notices] == [30.0]
    review_nudges = [
        row
        for row in nudges
        if any(
            review["run_id"] == "r-content-review" for review in row.get("reviews", ())
        )
    ]
    assert len(review_nudges) == 1, nudges
    nudge = review_nudges[0]
    assert (
        datetime.fromisoformat(nudge["observed_at"]) - origin
    ).total_seconds() >= 630
    assert nudge["counts"]["plan-review-unanswered"] == 1
    assert "r-content-review" in ticker.Ticker(width=240).render(nudge)
    assert PLAN in ticker.Ticker(width=240).render(nudge)
    assert (
        follow._StoredReviewNotices(PROJECT, SESSION, clock=lambda: 1600).poll() == []
    )
    for row in notices:
        assert row["plan"] == PLAN
        assert row["open_findings"] == 3
        assert row["held_count"] == 2
        assert "--answer" in row["next_command"]
        rendered = ticker.Ticker(width=180, model_aliases=()).render(row)
        assert PLAN in rendered
        assert "3 unanswered findings" in rendered
        assert "2 held requests" in rendered
        assert len(rendered) <= 180


def test_the_station_payload_carries_the_existing_held_request_count(fleet):
    _store_review()
    state = _publish()
    payload = obligation_snapshot.payload_for(state, SESSION)
    direct = obligations.obligations(PROJECT, SESSION)
    for answer in (payload, direct):
        held = [
            row for row in answer["obligations"] if row["kind"] == "plan-review-owed"
        ]
        assert len(held) == 1
        assert held[0]["held_count"] == 2
