"""A stale snapshot is a loss only when the producer that published it stopped.

Reported on 30 November: through long station ticks of ten to thirty minutes a
pane drew ``producer <project> lost: snapshot age Ns exceeds 120s; re-arm with:
reckon crew watch --ensure ...`` every 120 s, with N rising from 619 s to
1803 s, about 120 such rows in one pane each ending in ``producer <project>
restored``. Nothing needed re-arming: the station was alive and working, the
producer seat holder was alive, and crew transitions kept reaching the
follower. The snapshot was simply ageing while the process that owns it ran, so
the lost row and its remedy were both wrong, and repeating them was the noise.

These cases drive the pane's own producer notices over twenty minutes of
simulated time with no station publishing for the session and the snapshot
aged past its bound. The two cases are told apart only by the producer process
the snapshot records. While that process is alive the pane prints nothing and
the JSON stream carries at most one status record. When that process is gone
the pane prints exactly one lost row naming the re-arm remedy, and after the
snapshot is fresh again exactly one restored row.

Each case asserts the reading it builds is the one under test -- no station
answers, and the recorded producer reads alive or stopped -- so an absent or
misread fixture cannot pass for the behaviour being claimed.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from reckon.crew import obligation_snapshot
from reckon.crew.watch_unit import ProducerSnapshotNotices, watcher_ensure_line

PROJECT = "live-producer-fixture"
SESSION = "live-producer-session"
INSTANT = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
BOUND = obligation_snapshot.FRESHNESS_WINDOW_SECONDS
SAMPLE = obligation_snapshot.STAT_IDENTITY_INTERVAL_SECONDS
SIMULATED_SECONDS = 20 * 60
# The snapshot is already past the bound when the drive starts, and keeps ageing.
INITIAL_AGE = int(BOUND) + 80
# A pid no process can hold, so the recorded producer reads as stopped.
ABSENT_PID = 2_147_483_647


class Clock:
    """The pane's monotonic clock, which the fixture's wall clock follows."""

    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch, tmp_path) -> Clock:
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    reading = Clock()
    monkeypatch.setattr(
        obligation_snapshot,
        "_utc_now",
        lambda: INSTANT + timedelta(seconds=reading()),
    )
    return reading


def _producer(*, alive: bool) -> dict[str, Any]:
    """The producer record the snapshot carries, for one of the two cases."""
    if alive:
        pid: int = os.getpid()
        start = obligation_snapshot.process_start_time(pid)
        assert start is not None, "the live process must carry a start time"
    else:
        pid = ABSENT_PID
        start = "0"
    return {
        "pid": pid,
        "pid_start_time": start,
        "started_at": INSTANT.isoformat(),
        "code_stamp": "",
    }


def _publish(clock: Clock, *, alive: bool, age_seconds: float = INITIAL_AGE) -> None:
    """Publish the session's snapshot, recording the process under test."""
    computed = INSTANT + timedelta(seconds=clock() - age_seconds)
    obligation_snapshot.write_snapshot(
        PROJECT,
        SESSION,
        {
            "project": PROJECT,
            "session": SESSION,
            "computed_at": computed.isoformat(),
            "producer": _producer(alive=alive),
            "obligations": [],
        },
    )


def _assert_fixture_under_test(*, alive: bool) -> None:
    """Prove no station answers and the recorded producer reads as intended."""
    assert obligation_snapshot.read_station_answer(PROJECT, SESSION) is None, (
        "a station must not answer for the session in this fixture"
    )
    document = obligation_snapshot.read_snapshot(PROJECT, SESSION)
    assert document is not None, "the fixture published no snapshot"
    producer = document["producer"]
    assert obligation_snapshot._records_the_live_producer(producer) is alive, producer


def _drive(clock: Clock, *, samples: int) -> list[dict[str, Any]]:
    notices = ProducerSnapshotNotices(PROJECT, SESSION, clock=clock)
    received: list[dict[str, Any]] = []
    for _ in range(samples):
        received.extend(notices.poll())
        clock.value += SAMPLE
    return received


def test_a_live_producer_with_a_stale_snapshot_is_not_reported_lost(
    clock: Clock,
) -> None:
    """While the recorded producer runs, the pane prints nothing."""
    _publish(clock, alive=True)
    _assert_fixture_under_test(alive=True)

    received = _drive(clock, samples=int(SIMULATED_SECONDS / SAMPLE))

    printed = [row for row in received if row.get("pane_line", True)]
    assert printed == [], printed
    assert not any(row["event"] == "producer-lost" for row in received), received
    # At most one status record over the whole twenty minutes.
    assert len(received) <= 1, received
    if received:
        record = received[0]
        assert record["event"] == "producer-slow", record
        assert record["pane_line"] is False, record
        assert record["project"] == PROJECT and record["session"] == SESSION, record
        assert "re-arm" not in record["line"], record["line"]
        assert "no restart is needed" in record["line"], record["line"]


def test_a_stopped_producer_is_reported_lost_once_then_restored(
    clock: Clock,
) -> None:
    """A recorded producer that has stopped is one loss, and one restore."""
    _publish(clock, alive=False)
    _assert_fixture_under_test(alive=False)

    notices = ProducerSnapshotNotices(PROJECT, SESSION, clock=clock)
    received: list[dict[str, Any]] = []
    for _ in range(int(SIMULATED_SECONDS / SAMPLE)):
        received.extend(notices.poll())
        clock.value += SAMPLE

    lost = [row for row in received if row["event"] == "producer-lost"]
    assert len(lost) == 1, [row["event"] for row in received]
    row = lost[0]
    assert row["project"] == PROJECT and row["session"] == SESSION, row
    assert row["remedy"] == watcher_ensure_line(PROJECT), row
    assert row["remedy"] in row["line"], row["line"]
    assert row.get("pane_line", True) is True, row

    # The publication is current again: one restored row, and then silence.
    _publish(clock, alive=False, age_seconds=0)
    restored = notices.poll()
    assert [event["event"] for event in restored] == ["producer-restored"], restored
    assert restored[0].get("pane_line", True) is True, restored[0]
    assert restored[0]["project"] == PROJECT, restored[0]

    clock.value += SAMPLE
    assert notices.poll() == []
