"""A request held on its plan's review reaches a session that can answer it."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from reckon.crew import obligations, plan_review, queue_view, runs
from reckon.crew.admission import verdicts

PROJECT = "held-review-routing"
PLAN = "a-held-review-plan"
COORDINATOR = "coordinator"
SERVICE_SESSION = "admission-service"
SERVICE_RUN = "r-service-held"
COORDINATOR_RUN = "r-coordinator-working"
FINDING = "unanswered-section-check"
NOW = datetime(2030, 1, 1, 12, tzinfo=UTC)


def _plan_document() -> str:
    return (
        "<html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        '<meta name="reckon-type" content="plan">'
        f'<meta name="plan-slug" content="{PLAN}">'
        '<meta name="plan-status" content="active">'
        '<meta name="plan-version" content="3">'
        '<meta name="plan-section-declarations" '
        'content=\'{"work": "implementable"}\'>'
        "</head><body>"
        '<h2 id="work">Work</h2><p>Deliver the section.</p>'
        "</body></html>"
    )


@pytest.fixture()
def project(isolated_reckon_home, tmp_path, monkeypatch):
    docs = tmp_path / "repo" / "docs"
    (docs / "plans").mkdir(parents=True)
    (docs / "plans" / f"{PLAN}.html").write_text(_plan_document())
    mounts = isolated_reckon_home / "mounts.json"
    mounts.write_text(json.dumps({PROJECT: str(docs)}))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(mounts))
    return tmp_path


def _store_unanswered_review():
    return plan_review.store_plan_review(
        {
            "project": PROJECT,
            "plan_slug": PLAN,
            "plan_version": 3,
            "rubric": "plan_review",
            "review_run_id": "r-content-review",
            "session": "",
            "timestamp": NOW.isoformat(),
            "findings": [
                {
                    "id": FINDING,
                    "type": "reasoning",
                    "severity": "would-change",
                    "anchor": f"{PLAN}#work",
                    "text": "The section needs a measurable acceptance check.",
                }
            ],
            "responses": {},
            "section_digests": {"work": "work-digest"},
        }
    )


def _service_request(*, waited_for: float, run_id: str = SERVICE_RUN) -> dict:
    return {
        "run_id": run_id,
        "project": PROJECT,
        "session": SERVICE_SESSION,
        "phase": "held",
        "queued_at": (NOW - timedelta(seconds=waited_for + 60)).isoformat(),
        "node": {"id": "build-work", "plan": PLAN, "section": "work"},
        "queue_hold": {
            "automatic": True,
            "reason": "plan-review-owed",
            "detail": f"the plan's stored review carries an unanswered finding: {FINDING}",
            "started_at": (NOW - timedelta(seconds=waited_for)).isoformat(),
        },
    }


def _coordinator_run() -> dict:
    return {
        "run_id": COORDINATOR_RUN,
        "project": PROJECT,
        "session": COORDINATOR,
        "phase": "running",
        "plan": PLAN,
        "node": {"id": "coordinate", "plan": PLAN, "section": "work"},
    }


def _ownership(*, live: bool) -> dict:
    return {
        "plans": {
            PLAN: {
                "plan": PLAN,
                "coordinator": COORDINATOR if live else None,
                "tier": "coordinator" if live else "unowned",
                "live": live,
                "active": live,
            }
        }
    }


@pytest.fixture()
def coordinator_is(monkeypatch):
    def arrange(*, live: bool):
        from reckon.crew import plan_coordinator

        monkeypatch.setattr(
            plan_coordinator,
            "resolve_plan_coordinators",
            lambda *a, **k: _ownership(live=live),
        )
        # The reachability read is the harness's own answer. The arrangement
        # under test decides it here, so the routing is what is measured and not
        # the harness record of a session this test never started.
        monkeypatch.setattr(
            obligations,
            "_session_reachability",
            lambda sessions: dict.fromkeys(sessions, live),
        )

    return arrange


def test_the_live_coordinator_is_owed_the_services_held_request(
    project, coordinator_is
):
    """The coordinator's duty names the request the service cannot answer."""
    coordinator_is(live=True)
    pointers = [_service_request(waited_for=3600.0), _coordinator_run()]
    rows = obligations.plan_review_owed_items(
        pointers, session=COORDINATOR, project=PROJECT, now=NOW
    )
    assert [row["run_id"] for row in rows] == [SERVICE_RUN]
    assert rows[0]["kind"] == "plan-review-owed"
    assert rows[0]["held_count"] == 1


def test_the_routing_reads_the_shared_service_filed_rule(
    project, coordinator_is, monkeypatch
):
    """The routing asks the rule the compose stage asks, rather than its own copy."""
    from reckon.crew.admission import review_compose

    coordinator_is(live=True)
    monkeypatch.setattr(review_compose, "_is_service_filed", lambda pointer: False)
    rows = obligations.plan_review_owed_items(
        [_service_request(waited_for=3600.0)],
        session=COORDINATOR,
        project=PROJECT,
        now=NOW,
    )
    assert rows == [], "a copy of the rule kept routing after the shared one refused"


def test_a_launched_service_run_delivers_to_the_plan_coordinator(
    project, coordinator_is
):
    """A run the service filed charges its delivery duty to the coordinator."""
    coordinator_is(live=True)
    row = {
        "run_id": "r-launched",
        "session": SERVICE_SESSION,
        "project": PROJECT,
        "plan": PLAN,
        "classification": "complete",
    }
    pointer = {
        "run_id": "r-launched",
        "project": PROJECT,
        "session": SERVICE_SESSION,
        "node": {"id": "build-work", "plan": PLAN, "section": "work"},
    }
    assert obligations.duty_charge_session(row, pointer) == COORDINATOR


def test_a_hold_on_an_unanswerable_review_is_set_aside(project, coordinator_is):
    """With no coordinator and an unanswered finding, the hold has a reason."""
    _store_unanswered_review()
    coordinator_is(live=False)
    rows = obligations.set_aside_obligations(
        PROJECT, pointers=[_service_request(waited_for=3600.0)], now=NOW
    )
    assert [row["run_id"] for row in rows] == [SERVICE_RUN], (
        "a request held on a review no session can answer stayed an ordinary hold"
    )
    row = rows[0]
    assert row["status"] == "set-aside"
    assert row["kind"] == obligations.PLAN_REVIEW_UNANSWERABLE_KIND
    assert "unanswered finding" in row["reason"]


def test_the_set_aside_reason_reads_the_answer_stages_open_findings(
    project, coordinator_is, monkeypatch
):
    """The set-aside count is the answer stage's own read of an open review."""
    from reckon.crew.admission import answer_compose

    _store_unanswered_review()
    coordinator_is(live=False)
    monkeypatch.setattr(answer_compose, "_open_findings", lambda record, plan_path: [])
    rows = obligations.set_aside_obligations(
        PROJECT, pointers=[_service_request(waited_for=3600.0)], now=NOW
    )
    assert [
        row for row in rows if row["kind"] == obligations.PLAN_REVIEW_UNANSWERABLE_KIND
    ] == [], "a second copy of the open-findings read kept the reason"


class _StationStore:
    def __init__(self):
        self.values = {}
        self.events = []

    def station_value(self, key):
        return self.values.get(key)

    def set_station_value(self, key, value):
        self.values[key] = value

    def write_event(self, **kwargs):
        self.events.append(kwargs)


def test_the_set_aside_request_is_kept_apart_and_recorded_once(
    project, coordinator_is, monkeypatch
):
    """The queue lists it apart from waiting and parked requests, once."""
    _store_unanswered_review()
    coordinator_is(live=False)
    pointers = [_service_request(waited_for=3600.0)]
    monkeypatch.setattr(runs, "list_live", lambda *a, **k: list(pointers))
    view = queue_view.queue_view(PROJECT, now=NOW)
    assert [row["run_id"] for row in view["set_aside"]] == [SERVICE_RUN]
    assert SERVICE_RUN not in [row["run_id"] for row in view["requests"]]
    store = _StationStore()
    obligations._record_set_aside_obligations(store, PROJECT, now=NOW)
    obligations._record_set_aside_obligations(store, PROJECT, now=NOW)
    recorded = [event for event in store.events if event.get("run") == SERVICE_RUN]
    assert len(recorded) == 1, f"two passes recorded {len(recorded)} events"
    decisions = list((runs.crew_home() / "decisions").glob("*.json"))
    assert decisions == []


def test_the_pass_record_carries_the_oldest_plan_review_hold(project):
    """A pass carries how long its oldest held-on-review request has waited."""
    live = [
        _service_request(waited_for=40 * 3600.0),
        _service_request(waited_for=12 * 3600.0, run_id="r-younger-held"),
    ]
    oldest = verdicts._plan_review_hold_oldest_seconds(live, moment=NOW)
    assert oldest == 40 * 3600
    record = verdicts._pass_verdict_record(
        {"held_on_plan_review_oldest_seconds": oldest},
        lane="local",
        code_stamp="test-stamp",
    )
    assert record["held_on_plan_review_oldest_seconds"] == oldest
