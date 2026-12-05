"""An ended dispatcher's refusal reaches project dispatchers or one lead decision."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from reckon import ledger
from reckon.crew import (
    lost_session_work,
    lost_sessions,
    obligations,
    queue_landing,
    runs,
)
from reckon.crew.admission import launching
from reckon.node_exclusive_lock import LockHeld, exclusive_lock
from tests import test_a_landing_survives_a_moving_main as landing_fixture
from tests import test_an_orphaned_refusal_reaches_a_live_session as fixture

chain_repo = fixture.chain_repo
delivery = landing_fixture.delivery


@pytest.fixture()
def fleet(chain_repo: Path):
    with runs.follower_registration(
        fixture.PROJECT, fixture.LANE_SESSION, delivery="stream"
    ):
        state = runs.follower_state(fixture.PROJECT, fixture.LANE_SESSION)
        assert state["registered"], state
        yield chain_repo


def _refuse(repository: Path, run_id: str, session: str) -> None:
    fixture._queue(repository, run_id, session=session)
    pointer = dict(runs.read_pointer(run_id))
    pointer.pop("failure", None)
    pointer.pop("failure_at", None)
    pointer["role"] = "review"
    pointer["node"]["role"] = "review"
    pointer["created_at"] = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    pointer["queued_at"] = pointer["created_at"]
    runs._write_json(runs.pointer_path(run_id), pointer)
    retained, error = launching._record_queued_failure(pointer, fixture.REFUSAL_KIND)
    assert retained == run_id and error is None, (retained, error)


def _ended(session: str = fixture.ENDED_SESSION) -> None:
    fixture._record_session(session, pid=fixture.DEAD_PID)


def _onlooker() -> None:
    fixture._record_session(fixture.LANE_SESSION, pid=os.getpid())


def _decisions() -> list[dict]:
    return lost_session_work.open_decisions()


def test_a_follower_only_session_is_not_charged(fleet: Path) -> None:
    _ended()
    _onlooker()
    _refuse(fleet, "r-ended-review", fixture.ENDED_SESSION)

    payload = obligations.obligations(fixture.PROJECT, fixture.LANE_SESSION)

    assert fixture._orphan_row(payload, "r-ended-review") is None, payload[
        "obligations"
    ]
    assert len(_decisions()) == 1, _decisions()
    assert _decisions()[0]["orphaned_refusals"][0]["run_id"] == "r-ended-review"


def test_concurrent_refusals_preserve_both_writers(fleet: Path, monkeypatch) -> None:
    _ended()
    _refuse(fleet, "r-seed", fixture.ENDED_SESSION)
    read_decisions = lost_session_work.open_decisions
    seed = read_decisions()[0]["orphaned_refusals"][0]
    snapshots = Barrier(2, timeout=10)

    def same_snapshot():
        records = read_decisions()
        snapshots.wait()
        return records

    monkeypatch.setattr(lost_session_work, "open_decisions", same_snapshot)

    def record(run_id):
        lost_session_work.refresh_orphaned_refusals(
            fixture.PROJECT,
            [{**seed, "run_id": run_id}],
            moment=datetime.now(UTC),
            run_ids={run_id},
        )

    with ThreadPoolExecutor(max_workers=2) as writers:
        pending = [writers.submit(record, run_id) for run_id in ("r-first", "r-second")]
        for result in pending:
            result.result(timeout=15)

    decisions = read_decisions()
    assert len(decisions) == 1, decisions
    assert {row["run_id"] for row in decisions[0]["orphaned_refusals"]} == {
        "r-seed",
        "r-first",
        "r-second",
    }


def test_a_refusal_write_holds_the_session_lock(fleet: Path, monkeypatch) -> None:
    from reckon.crew import lead_decisions

    _ended()
    _refuse(fleet, "r-seed", fixture.ENDED_SESSION)
    seed = _decisions()[0]["orphaned_refusals"][0]
    store = lead_decisions.record_decision_at
    refused = []

    def guarded_store(*args, **kwargs):
        path = lost_session_work.decision_path(fixture.ENDED_SESSION).with_suffix(
            ".lock"
        )
        with (
            pytest.raises(LockHeld, match="lock held"),
            exclusive_lock(path, blocking=False),
        ):
            pytest.fail("a concurrent writer entered the session transaction")
        refused.append(path)
        return store(*args, **kwargs)

    monkeypatch.setattr(lead_decisions, "record_decision_at", guarded_store)
    lost_session_work.refresh_orphaned_refusals(
        fixture.PROJECT,
        [{**seed, "run_id": "r-second"}],
        moment=datetime.now(UTC),
        run_ids={"r-second"},
    )
    assert len(refused) == 1


def test_the_decision_is_raised_at_refusal_before_the_lost_threshold(
    fleet: Path,
) -> None:
    _ended()
    _onlooker()
    _refuse(fleet, "r-ended-review", fixture.ENDED_SESSION)

    assert not lost_sessions.session_lost(fixture.ENDED_SESSION, fixture.PROJECT)[
        "lost"
    ]
    decisions = _decisions()
    assert len(decisions) == 1, decisions
    assert decisions[0]["id"] == lost_session_work.decision_id(fixture.ENDED_SESSION)
    assert decisions[0]["records"] == [], decisions[0]
    row = decisions[0]["orphaned_refusals"][0]
    assert row["run_id"] == "r-ended-review"
    assert fixture.REFUSAL_KIND in row["reason"]
    assert row["next_command"]
    from reckon.crew.lead_decisions import read_decisions

    view = read_decisions(fixture.PROJECT)
    assert view["decisions"][0]["orphaned_refusals"][0]["run_id"] == "r-ended-review"
    own = obligations.obligations(fixture.PROJECT, fixture.ENDED_SESSION)
    assert any(row["run_id"] == "r-ended-review" for row in own["obligations"])


def test_a_ledger_only_dispatcher_takes_the_refusals_and_withdraws_the_decision(
    fleet: Path,
) -> None:
    _ended()
    _onlooker()
    _refuse(fleet, "r-ended-review", fixture.ENDED_SESSION)
    assert len(_decisions()) == 1, _decisions()
    fixture._record_session(fixture.PROJECT_SESSION, pid=os.getpid())
    ledger.run_path(fixture.PROJECT, "r-finished").parent.mkdir(
        parents=True, exist_ok=True
    )
    ledger.write_run_file(
        fixture.PROJECT,
        {
            "run_id": "r-finished",
            "session": fixture.PROJECT_SESSION,
            "dispatched_at": datetime.now(UTC).isoformat(),
            "phase": "promoted",
        },
    )
    assert not any(p["session"] == fixture.PROJECT_SESSION for p in runs.list_live())

    payload = obligations.obligations(fixture.PROJECT, fixture.PROJECT_SESSION)
    row = fixture._orphan_row(payload, "r-ended-review")
    assert row is not None, payload["obligations"]
    assert row["ended_session"] == fixture.ENDED_SESSION
    assert (
        fixture._orphan_row(
            obligations.obligations(fixture.PROJECT, fixture.LANE_SESSION),
            "r-ended-review",
        )
        is None
    )
    assert _decisions() == []
    closed = json.loads(
        lost_session_work.decision_path(fixture.ENDED_SESSION).read_text()
    )
    assert closed["choice"] == "withdrawn", closed
    assert closed["orphaned_refusals"] == []


def test_the_refusal_joins_the_same_decision_when_implement_work_is_lost(
    fleet: Path,
) -> None:
    _ended()
    _refuse(fleet, "r-ended-review", fixture.ENDED_SESSION)
    record = _decisions()[0]
    fixture._queue(fleet, "r-implement", session=fixture.ENDED_SESSION)
    answer = {
        "session": fixture.ENDED_SESSION,
        "lost": True,
        "last_heard_at": "2020-01-01T00:00:00+00:00",
    }
    raised = lost_session_work.raise_lost_session_work(
        runs.list_live(), answers=[answer]
    )
    assert raised["errors"] == [], raised
    decisions = _decisions()
    assert len(decisions) == 1 and decisions[0]["id"] == record["id"]
    assert decisions[0]["orphaned_refusals"][0]["run_id"] == "r-ended-review"
    assert {row["run_id"] for row in decisions[0]["records"]} == {"r-implement"}
    fixture._record_session(fixture.PROJECT_SESSION, pid=os.getpid())
    fixture._queue(fleet, "r-live", session=fixture.PROJECT_SESSION)
    obligations.obligations(fixture.PROJECT, fixture.PROJECT_SESSION)
    remaining = _decisions()[0]
    assert remaining["orphaned_refusals"] == []
    assert remaining["records"][0]["run_id"] == "r-implement"
    assert lost_session_work.skip_lost_session_landings(
        runs.read_pointer("r-implement")
    )


def test_a_refusal_only_decision_does_not_stop_another_landing(delivery, monkeypatch):
    session = landing_fixture.SESSION
    project = landing_fixture.PROJECT
    _ended(session)
    pointer = dict(runs.read_pointer(landing_fixture.RUN))
    review = {
        "run_id": "r-refused-review",
        "project": project,
        "session": session,
        "repo": str(delivery["repo"]),
        "phase": "queued",
        "role": "review",
        "created_at": datetime.now(UTC).isoformat(),
        "node": {
            "id": "refused-review",
            "plan": landing_fixture.PLAN,
            "section": "s1",
            "role": "review",
        },
    }
    runs._write_json(runs.pointer_path("r-refused-review"), review)
    retained, error = launching._record_queued_failure(review, fixture.REFUSAL_KIND)
    assert retained == "r-refused-review" and error is None
    assert _decisions()[0]["orphaned_refusals"][0]["run_id"] == "r-refused-review"
    assert not lost_sessions.session_lost(session, project)["lost"]
    assert lost_session_work.skip_lost_session_landings(pointer) == ""
    landing_fixture._record(
        landing_fixture.RUN, head=delivery["head"], main_sha=delivery["base"]
    )
    landed = landing_fixture._land(monkeypatch)

    result = queue_landing.land_once()

    assert result["landed"] == [landing_fixture.RUN], result
    assert landed == [landing_fixture.RUN]
