"""An unchanged unanswered record keeps the station snapshot's export identity.

The station retains a session's unanswered obligation set once, on its view,
with the instant that set was recorded. The exported snapshot stamps each such
record with an age measured from the export instant, so building the snapshot
twice over the same unchanged fleet produces two bodies that differ only in
the record's age -- and two *identities* that differ with it, before this node.
export therefore saw a change at every pass and rewrote the file at its ten
second minimum interval instead of on its ninety-second heartbeat, on shared
storage every off-node session reads.

Three properties are measured here, all through the export a reader consumes:

* an unchanged record keeps the export identity, so the second pass writes
  nothing before the heartbeat falls due;
* over ten simulated minutes of station ticks the file is rewritten exactly
  once per heartbeat interval -- neither the station's own beat nor the minimum
  export interval causes a rewrite;
* a reader still sees the record's age, advanced by the elapsed time, which is
  what makes the identity age-free rather than merely stale.
"""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import (
    lost_session_work,
    obligation_snapshot,
    station_obligations,
    station_store,
)

PROJECT = "snapshot-identity-fixture"
SESSION = "snapshot-identity-session"
RETAINED_RUN_ID = "run-retained-unanswered"
RECORDED_AT = datetime(2026, 12, 6, 0, 0, tzinfo=UTC)
# A station ticks on its own beat, well inside the export's minimum interval.
TICK_SECONDS = 5.0
MIN_EXPORT_SECONDS = station_obligations.EXPORT_MIN_INTERVAL_SECONDS
HEARTBEAT_SECONDS = station_obligations.EXPORT_HEARTBEAT_REFRESH_SECONDS


@pytest.fixture()
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(home / "mounts.json"))
    return home


@pytest.fixture()
def runtime_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "runtime"
    root.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root))
    return root


def _stored_document() -> dict[str, object]:
    """One stored session document with an empty owed set."""
    return {
        "project": PROJECT,
        "session": SESSION,
        "computed_at": RECORDED_AT.isoformat(),
        "obligations": [],
        "acknowledged": [],
        "summary": {"count": 0},
    }


@pytest.fixture()
def store(runtime_root: Path):
    """A station store holding one session's document and its beat."""
    station = station_store.StationStore(runtime_root)
    station.connect()
    station.write_obligation(
        SESSION,
        {"identity": "fixture-identity", "document": _stored_document()},
        changed_at=RECORDED_AT,
    )
    station.heartbeat(now=RECORDED_AT)
    yield station
    station.close()


@pytest.fixture()
def retained_record(config_home: Path) -> str:
    """Retain one unanswered obligation set on the station view."""
    recorded = lost_session_work.record_stalled_session_work(
        {
            "project": PROJECT,
            "session": SESSION,
            "obligations": [
                {
                    "run_id": RETAINED_RUN_ID,
                    "kind": "delivered-unlanded",
                    "age_seconds": 120,
                }
            ],
        },
        state={"set_digest": "digest-retained", "classification": "silent"},
        moment=RECORDED_AT,
    )
    assert lost_session_work.stalled_work(PROJECT), "the record was not retained"
    return recorded


def _export(
    store: station_store.StationStore,
    config_home: Path,
    *,
    now: datetime,
) -> Path | None:
    return station_obligations.export_snapshot(
        store,
        project=PROJECT,
        home=config_home / "crew",
        now=now,
    )


def _unanswered_rows(payload: dict[str, object]) -> list[dict[str, object]]:
    rows = payload.get("obligations")
    assert isinstance(rows, list)
    return [
        row
        for row in rows
        if isinstance(row, dict) and row.get("kind") == "unanswered-obligations"
    ]


def test_an_unchanged_record_keeps_the_export_identity(
    store,
    retained_record: str,
    config_home: Path,
) -> None:
    """A retained record's advancing age is not a change to the snapshot."""
    path = _export(store, config_home, now=RECORDED_AT)
    assert path is not None, "the first export always writes"
    before = path.stat()
    body = path.read_bytes()

    later = RECORDED_AT + timedelta(seconds=MIN_EXPORT_SECONDS + 10)
    store.heartbeat(now=later)
    written = _export(store, config_home, now=later)

    assert written is None, "an unchanged record rewrote the export"
    after = path.stat()
    assert (after.st_mtime_ns, after.st_ino) == (before.st_mtime_ns, before.st_ino)
    assert path.read_bytes() == body


def test_the_file_is_written_once_per_heartbeat_interval(
    store,
    retained_record: str,
    config_home: Path,
) -> None:
    """Ten minutes of ticks leave exactly one rewrite per 90-second beat."""
    path = _export(store, config_home, now=RECORDED_AT)
    assert path is not None, "the first export always writes"

    writes = [0.0]
    inode = path.stat().st_ino
    ticks = int(600 / TICK_SECONDS)
    for step in range(1, ticks + 1):
        elapsed = step * TICK_SECONDS
        when = RECORDED_AT + timedelta(seconds=elapsed)
        store.heartbeat(now=when)
        written = _export(store, config_home, now=when)
        if written is None:
            continue
        assert path.stat().st_ino != inode, "a write left the file in place"
        inode = path.stat().st_ino
        writes.append(elapsed)

    assert len(writes) == 7, f"writes at {writes}, expected one per beat"
    gaps = [b - a for a, b in itertools.pairwise(writes)]
    assert gaps and all(gap == HEARTBEAT_SECONDS for gap in gaps), writes
    assert writes[1] == HEARTBEAT_SECONDS, writes


def test_a_reader_sees_the_record_age_advance(
    store,
    retained_record: str,
    config_home: Path,
    tmp_path: Path,
) -> None:
    """The identity is age-free, and the age a reader gets still moves."""
    first = _export(store, config_home, now=RECORDED_AT)
    assert first is not None
    outset = _unanswered_rows(
        json.loads(first.read_text(encoding="utf-8"))["sessions"][SESSION]
    )
    assert outset and outset[0]["age_seconds"] == 0, outset

    later = RECORDED_AT + timedelta(seconds=HEARTBEAT_SECONDS)
    store.heartbeat(now=later)
    rewritten = _export(store, config_home, now=later)
    assert rewritten is not None, "the heartbeat rewrite did not happen"

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    answer = obligation_snapshot.read_station_answer(
        PROJECT,
        SESSION,
        now=later,
        environ={"XDG_RUNTIME_DIR": str(elsewhere)},
        home=config_home / "crew",
    )
    assert answer is not None, "the export was not readable from off the node"
    payload = answer["payload"]
    assert isinstance(payload, dict)
    rows = _unanswered_rows(payload)
    assert rows and rows[0]["age_seconds"] == int(HEARTBEAT_SECONDS), rows
