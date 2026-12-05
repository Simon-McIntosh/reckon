"""Only a live owner receives its owed-set row, with a way to defer an item."""

import json
import os
import shlex
from datetime import UTC, datetime, timedelta

import pytest

from reckon import crew_follow_commands as follow
from reckon.crew import harness_sessions, obligations, station_obligations, ticker
from reckon.crew.admission.queueing import SERVICE_SESSION

PROJECT = "owner-fixture"
SESSION = "live-coordinator"
OTHER = "live-onlooker"
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def payload(session):
    return {
        "project": PROJECT,
        "session": session,
        "obligations": [
            {
                "kind": "landing-refused",
                "run_id": "refused-run",
                "reason": "the delivered head fails its gate",
                "next_command": "repair refused-run",
                "age_seconds": 300,
            }
        ],
    }


@pytest.fixture
def owners(isolated_reckon_home, monkeypatch):
    directory = harness_sessions.sessions_dir()
    directory.mkdir(parents=True)
    for session in (SESSION, OTHER, SERVICE_SESSION):
        (directory / f"{session}.json").write_text(
            json.dumps({"sessionId": session, "pid": os.getpid()})
        )
    monkeypatch.setattr(station_obligations, "live_host_sessions", lambda _: set())
    return directory


def pane_rows(session):
    notices = follow._ObligationNudges(PROJECT, session, clock=lambda: 0)
    path = follow.follower_row_path(session=session)
    return [row for event in notices.poll() for row in path.feed(event, now=0)]


def test_only_the_live_sessions_own_pane_draws_its_nudge(owners):
    for owner in (SERVICE_SESSION, SESSION):
        obligations.schedule_obligation_nudge(payload(owner), now=NOW)
    rows = {owner: pane_rows(owner) for owner in (SERVICE_SESSION, SESSION, OTHER)}
    assert rows[SERVICE_SESSION] == [], rows[SERVICE_SESSION]
    assert rows[OTHER] == []
    assert len(rows[SESSION]) == 1
    row = rows[SESSION][0]
    assert row["session"] == SESSION
    assert follow.follower_row_path(session=OTHER).feed(row, now=0) == []
    assert not obligations.read_nudge_state(PROJECT, SERVICE_SESSION).get("nudge")


def test_the_row_names_how_to_acknowledge_its_item(owners):
    obligations.schedule_obligation_nudge(payload(SESSION), now=NOW)
    row = pane_rows(SESSION)[0]
    command = shlex.split(row.get("ack_command", ""))
    assert command[:5] == ["reckon", "crew", "ack", "--run", "refused-run"]
    assert "--reason" in command and "--until" in command
    line = ticker.Ticker(width=240, color=False).render(row)
    assert "reckon crew ack" in line, line
    assert "crew view obligations" in line, line
    assert len(line) <= 240
    row.pop("ack_command")
    assert "reckon crew ack" in ticker.Ticker(width=240, color=False).render(row)


@pytest.mark.parametrize("owner", ["unknown-owner", "ended-coordinator", ""])
def test_an_owner_without_a_live_session_is_not_scheduled(owners, owner):
    if owner == "ended-coordinator":
        (owners / f"{owner}.json").write_text(
            json.dumps({"sessionId": owner, "pid": 2147483647})
        )
    obligations.schedule_obligation_nudge(payload(owner), now=NOW)
    assert not obligations.read_nudge_state(PROJECT, owner).get("nudge")


@pytest.mark.parametrize(
    "owner", [SERVICE_SESSION, "unknown-owner", "ended-coordinator"]
)
def test_a_retained_row_cannot_bypass_owner_validation(owners, owner):
    obligations.schedule_obligation_nudge(payload(SESSION), now=NOW)
    row = dict(obligations.read_nudge_state(PROJECT, SESSION)["nudge"], session=owner)
    path = obligations._nudge_path(PROJECT, owner)
    path.write_text(json.dumps({"nudge": row}))
    if owner == "ended-coordinator":
        (owners / f"{owner}.json").write_text(
            json.dumps({"sessionId": owner, "pid": 2147483647})
        )
    assert pane_rows(owner) == []
    assert follow.follower_row_path(session=owner).feed(row, now=0) == []
    assert not obligations.read_nudge_state(PROJECT, owner).get("delivered_nudge_id")


def test_a_session_that_ends_after_scheduling_gets_no_row(owners):
    obligations.schedule_obligation_nudge(payload(SESSION), now=NOW)
    (owners / f"{SESSION}.json").write_text(
        json.dumps({"sessionId": SESSION, "pid": 2147483647})
    )
    assert pane_rows(SESSION) == []


def test_a_live_host_supplies_session_evidence_without_a_harness_record(
    owners, monkeypatch
):
    (owners / f"{SESSION}.json").unlink()
    monkeypatch.setattr(station_obligations, "live_host_sessions", lambda _: {SESSION})
    obligations.schedule_obligation_nudge(payload(SESSION), now=NOW)
    assert len(pane_rows(SESSION)) == 1


def test_a_proxy_host_cannot_revive_an_ended_harness_session(owners, monkeypatch):
    (owners / f"{SESSION}.json").write_text(
        json.dumps({"sessionId": SESSION, "pid": 2147483647})
    )
    monkeypatch.setattr(station_obligations, "live_host_sessions", lambda _: {SESSION})
    obligations.schedule_obligation_nudge(payload(SESSION), now=NOW)
    assert pane_rows(SESSION) == []


def test_a_live_owners_rebuilt_set_keeps_its_digest_and_acknowledgement(owners):
    rows = []
    digests = set()
    for seconds in range(0, 3601, 60):
        now = NOW + timedelta(seconds=seconds)
        for owner in (SESSION, SERVICE_SESSION):
            owed = payload(owner)
            owed["obligations"][0]["created_at"] = now.isoformat()
            owed["obligations"][0]["age_seconds"] = seconds
            obligations.schedule_obligation_nudge(owed, now=now)
        rows.extend(pane_rows(SESSION))
        digests.add(obligations.read_nudge_state(PROJECT, SESSION)["set_digest"])
        assert pane_rows(SERVICE_SESSION) == []
        assert pane_rows(OTHER) == []
    assert len(digests) == 1
    assert len(rows) == 1
    assert rows[0]["set_digest"] in digests
    assert "reckon crew ack --run refused-run" in rows[0]["ack_command"]
    assert "reckon crew ack" in ticker.Ticker(width=240, color=False).render(rows[0])
    assert follow.follower_row_path(session=OTHER).feed(rows[0], now=0) == []
