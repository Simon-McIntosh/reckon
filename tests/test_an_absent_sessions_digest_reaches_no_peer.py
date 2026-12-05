"""An owed digest belongs to its session even when another pane observes it."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from reckon import crew_follow_commands as follow
from reckon.crew import harness_sessions, obligations, runs, ticker
from reckon.crew.station_store import StationStore
from reckon.crew.station_subscriber import StationSubscriber

PROJECT = "digest-routing"
LIVE = "live-coordinator"
ABSENT = "absent-coordinator"
ORIGIN = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def sessions(tmp_path, monkeypatch, isolated_reckon_home):
    directory = tmp_path / "harness-sessions"
    directory.mkdir()
    monkeypatch.setenv(harness_sessions.HARNESS_SESSIONS_DIR_ENV, str(directory))

    def record(session, pid):
        (directory / f"{session}.json").write_text(
            json.dumps({"sessionId": session, "name": session, "pid": pid})
        )

    record(LIVE, os.getpid())
    record(ABSENT, os.getpid())
    assert harness_sessions.ended({LIVE, ABSENT}) == set()
    assert not runs.follower_state(PROJECT, ABSENT)["live"]
    return record


def _schedule(session, seconds):
    obligations.schedule_obligation_nudge(
        {
            "project": PROJECT,
            "session": session,
            "obligations": [
                {
                    "kind": "landing-refused",
                    "run_id": f"{session}-run-{seconds}",
                    "age_seconds": 900,
                    "reason": f"{session} needs a repair",
                    "next_command": f"repair {session}-run-{seconds}",
                }
            ],
        },
        now=ORIGIN + timedelta(seconds=seconds),
    )
    return obligations.read_nudge_state(PROJECT, session)["nudge"]


def _digest(session, seconds):
    row = _schedule(session, seconds)
    assert row["session"] == session
    assert row["event"] == "obligation-nudge"
    assert row["urgent"], row
    return row


@pytest.mark.parametrize("observe_absent", [False, True])
@pytest.mark.parametrize("transport", ["stream", "station"])
def test_only_the_live_sessions_digest_is_drawn_as_its_peer_ends(
    sessions, tmp_path, observe_absent, transport
):
    observed = (ABSENT,) if observe_absent else ()
    path = follow.follower_row_path(session=LIVE, observed=observed)
    store = StationStore(tmp_path / "runtime") if transport == "station" else None
    writer = StationStore(tmp_path / "runtime") if store is not None else None
    clock = [ORIGIN.timestamp()]
    subscriber = (
        StationSubscriber(
            store, PROJECT, session=LIVE, observed=observed, clock=lambda: clock[0]
        )
        if store is not None
        else None
    )
    notices = follow._ObligationNudges(PROJECT, LIVE, clock=lambda: clock[0])
    foreign = _digest(ABSENT, 0)
    try:
        for seconds, ended in ((0, False), (60, True)):
            if ended:
                sessions(ABSENT, 2_147_483_647)
            assert harness_sessions.ended({LIVE, ABSENT}) == (
                {ABSENT} if ended else set()
            )
            assert not runs.follower_state(PROJECT, ABSENT)["live"]
            clock[0] = (ORIGIN + timedelta(seconds=seconds)).timestamp()
            own = _digest(LIVE, seconds)
            assert notices.poll() == [own]
            assert (
                obligations.read_nudge_state(PROJECT, LIVE)["delivered_nudge_id"]
                == own["nudge_id"]
            )
            if ended:
                new_row = _schedule(ABSENT, seconds)
                assert new_row is None
                claimed = obligations.claim_obligation_nudge(
                    PROJECT, ABSENT, foreign["nudge_id"]
                )
                assert claimed is False
                print(
                    f"ENDED_DIGEST session={ABSENT} new_row={new_row} claimed={claimed}"
                )
            # A broadcaster can replay a row queued before its owner ended.
            if store is None:
                drawn = [
                    row
                    for event in (foreign, own, foreign)
                    for row in path.feed(event, now=clock[0])
                ]
                drawn.extend(path.flush(now=float("inf")))
            else:
                # Broadcast delivery makes the pane's owner guard answer even
                # when the upstream audience does not narrow the row for it.
                for event in (foreign, own, foreign):
                    writer.write_event(
                        audience="*",
                        at=ORIGIN + timedelta(seconds=seconds),
                        project=PROJECT,
                        run="",
                        kind=event["event"],
                        from_state=None,
                        to_state=None,
                        payload=event,
                    )
                drawn = list(subscriber.poll())
                drawn.extend(subscriber.flush())
            assert "delivered_nudge_id" not in obligations.read_nudge_state(
                PROJECT, ABSENT
            )
            assert len(drawn) == 1, drawn
            assert {key: drawn[0][key] for key in own} == own
            lines = [ticker.Ticker(width=400, color=False).render(row) for row in drawn]
            assert all(row["session"] == LIVE for row in drawn), drawn
            assert LIVE in lines[0]
            assert all(ABSENT not in line for line in lines), lines
    finally:
        if writer is not None:
            writer.close()
        if store is not None:
            store.close()


def test_a_live_follower_claims_only_its_own_scheduled_digest(sessions):
    own = _digest(LIVE, 0)
    foreign = _digest(ABSENT, 0)
    notices = follow._ObligationNudges(PROJECT, LIVE, clock=lambda: 0)
    assert notices.poll() == [own]
    assert (
        obligations.read_nudge_state(PROJECT, LIVE)["delivered_nudge_id"]
        == own["nudge_id"]
    )
    assert "delivered_nudge_id" not in obligations.read_nudge_state(PROJECT, ABSENT)
    assert obligations.read_nudge_state(PROJECT, ABSENT)["nudge"] == foreign
