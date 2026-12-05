"""A stored review duty reaches its coordinator even on a silent run stream."""

from __future__ import annotations

import json
import subprocess
import threading
from datetime import UTC, datetime

import pytest

from reckon import crew_follow_commands as follow
from reckon.crew import obligation_snapshot, obligations, plan_review, runs, ticker
from reckon.crew.station_store import StationStore
from reckon.crew.station_subscriber import StationSubscriber

PROJECT = "review-pane"
PLAN = "a-held-plan"
SESSION = "coordinator"
OTHER = "onlooker"
FINDINGS = ("reuse-owner", "measure-refusal", "answer-routing")


@pytest.fixture()
def fleet(isolated_reckon_home, tmp_path, monkeypatch):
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


def _store_review():
    return plan_review.store_plan_review(
        {
            "project": PROJECT,
            "plan_slug": PLAN,
            "plan_version": 1,
            "rubric": "plan_review",
            "review_run_id": "r-content-review",
            "session": "",
            "timestamp": datetime.now(tz=UTC).isoformat(),
            "findings": [
                {"id": key, "type": "wiring", "severity": "would-change"}
                for key in FINDINGS
            ],
            "responses": {},
            "section_digests": {"work": "work-digest"},
        }
    )


def _publish():
    state = obligation_snapshot.fleet_state(PROJECT)
    for session in (SESSION, OTHER):
        payload = obligation_snapshot.payload_for(state, session)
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
    """Store after attach; repeat while held; answers end it without a new tick."""
    now = [0.0]
    stop = threading.Event()
    stored = []
    _publish()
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
            stored.append(_store_review())
            state = _publish()
            duty = state.plan_review_findings[SESSION]
            assert len(duty) == 1 and duty[0]["unanswered_count"] == 3
            assert OTHER not in state.plan_review_findings
        if now[0] == 360.0:
            for key in FINDINGS:
                record = json.loads(stored[0].read_text())
                plan_review.record_response(
                    record,
                    key,
                    action="declined",
                    reason="covered by existing work",
                    by=SESSION,
                )
        if now[0] >= 690.0:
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
    expected = 2 if session == SESSION else 0
    assert len(notices) == expected, notices
    if session == OTHER:
        return
    assert [row["noticed_at"] for row in notices] == [30.0, 330.0]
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
