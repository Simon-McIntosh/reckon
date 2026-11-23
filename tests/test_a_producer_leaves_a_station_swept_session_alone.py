"""A producer leaves a session the station has just swept alone.

The station sweeps each live session on its own beat, and the project's watch
producer sweeps the sessions nobody is following. Both pass over the same
sessions, and each pass classifies every run in one, spawning git and reading
review records on shared storage. The station's pass records what it covered,
per session, so the station's coverage is what the producer reads.

Every sweep here runs against a temporary configuration home; nothing launches.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from reckon.crew import station
from reckon.crew.resumption import sweep
from reckon.crew.runs import (
    WATCHER_SWEEP_GRACE_SECONDS,
    sweep_unfollowed_sessions,
)

PROJECT = "producer-station-sweep-probe"
SESSION = "swept-session"


def _pointer(run_id: str) -> dict:
    """A live pointer for one session nobody is following.

    Its newest evidence is three hours old, so the producer's own attendance
    grace has passed and the session is due a sweep.
    """
    created = datetime.now(tz=UTC) - timedelta(hours=3)
    return {
        "run_id": run_id,
        "project": PROJECT,
        "session": SESSION,
        "created_at": created.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "phase": "working",
        "log_path": f"/nonexistent/{run_id}.jsonl",
    }


def _station_sweeps(pointer: dict) -> None:
    """Run the per-session sweep the station's beat runs."""
    sweep(
        PROJECT,
        session=SESSION,
        pointers=[pointer],
        writer=dict(station.SWEEP_WRITER),
    )


def _producer_report(pointer: dict) -> dict:
    return sweep_unfollowed_sessions(PROJECT, pointers=[pointer])


def _skipped_reason(report: dict, session: str) -> str | None:
    for row in report["skipped"]:
        if row["session"] == session:
            return str(row.get("reason"))
    return None


def _was_swept(report: dict, session: str) -> bool:
    return any(row["session"] == session for row in report["swept"])


def test_a_fresh_station_sweep_keeps_the_producer_away(home) -> None:
    """The station covered this session, and the skip says so."""
    pointer = _pointer("r-20261123T170000000000-station-swept")
    _station_sweeps(pointer)

    report = _producer_report(pointer)

    assert _was_swept(report, SESSION) is False
    assert _skipped_reason(report, SESSION) == "station-swept"


def test_a_station_sweep_past_the_grace_does_not_cover_the_session(
    home, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A station record older than the producer's grace no longer covers it."""
    from reckon.crew import resumption as resumption_module

    pointer = _pointer("r-20261123T170000000000-old-station-swept")
    stale = datetime.now(tz=UTC) - timedelta(seconds=WATCHER_SWEEP_GRACE_SECONDS + 60)
    monkeypatch.setattr(
        resumption_module,
        "_utc_now",
        lambda: stale.isoformat(timespec="seconds").replace("+00:00", "Z"),
    )
    _station_sweeps(pointer)

    report = _producer_report(pointer)

    assert _was_swept(report, SESSION) is True
    assert _skipped_reason(report, SESSION) != "station-swept"


def test_a_project_with_no_station_record_is_swept_as_before(home) -> None:
    """No station has swept here, so the producer covers the session itself."""
    pointer = _pointer("r-20261123T170000000000-never-station-swept")

    report = _producer_report(pointer)

    assert _was_swept(report, SESSION) is True
    assert _skipped_reason(report, SESSION) is None
