"""A station tick classifies each terminal run once, not once per reader.

The classify stage takes every live run's classification, or serves it from the
reuse cache when its inputs and liveness are unchanged. The live-work reading
that follows asks each terminal run whether it still owes its coordinator a
duty, and that question needs the full classification row, which the snapshot
does not keep. It used to classify every terminal run again from scratch, on
every tick, which was the largest single cost of the per-project refresh. The
classify stage now hands each run's validated reuse key and full row to the
live-work reading.
"""

from __future__ import annotations

import pytest

from reckon.crew import obligations, recovery, recovery_watch, station_subscriber


@pytest.fixture(autouse=True)
def _isolated_rows(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(recovery_watch, "_CLASSIFICATION_ROWS", {})


@pytest.fixture
def classifications(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def classify(pointer, **_kwargs):
        calls.append(str(pointer["run_id"]))
        return {"run_id": pointer["run_id"], "classification": "blocked"}

    monkeypatch.setattr(recovery, "classify_pointer", classify)
    monkeypatch.setattr(station_subscriber, "_review_grace", lambda project: 0)
    monkeypatch.setattr(obligations, "_live_review_runs", lambda *pair: set())
    return calls


def _pointer(run_id: str) -> dict:
    return {"run_id": run_id, "phase": "complete", "project": "p", "session": "s"}


def test_a_held_row_is_read_without_classifying(classifications):
    pointers = [_pointer("r-1"), _pointer("r-2")]
    rows = {
        "r-1": ("k1", {"run_id": "r-1", "classification": "blocked"}),
        "r-2": ("k2", {"run_id": "r-2", "classification": "blocked"}),
    }
    live, unowned, sessions = station_subscriber.live_work_populations(
        pointers, classified=rows
    )
    assert classifications == []
    # The duty still comes from the row: a blocked run keeps its session owed.
    assert live and sessions == ["s"] and not unowned


def test_a_key_without_a_row_is_classified_once_and_held(classifications):
    pointer = _pointer("r-1")
    station_subscriber.live_work_populations(
        [pointer], classified={"r-1": ("k1", None)}
    )
    assert classifications == ["r-1"]
    assert recovery_watch._held_classification_row("r-1", "k1") is not None
    # The next tick's classify stage serves the held row under the same key.
    station_subscriber.live_work_populations(
        [pointer],
        classified={
            "r-1": ("k1", recovery_watch._held_classification_row("r-1", "k1"))
        },
    )
    assert classifications == ["r-1"]


def test_a_run_the_pass_did_not_see_is_classified_as_before(classifications):
    station_subscriber.live_work_populations([_pointer("r-1")], classified={})
    station_subscriber.live_work_populations([_pointer("r-2")])
    assert classifications == ["r-1", "r-2"]


def test_a_row_held_under_another_key_is_not_served():
    recovery_watch.hold_classification_row("r-1", "k1", {"run_id": "r-1"})
    assert recovery_watch._held_classification_row("r-1", "k1") == {"run_id": "r-1"}
    # Any moved input moves the key, and a row taken at the old key is stale.
    assert recovery_watch._held_classification_row("r-1", "k2") is None


def _watch(monkeypatch, *, key: str, alive: bool):
    """Run one classify-stage poll of r-1 with its inputs reduced to a key."""
    monkeypatch.setattr(recovery_watch, "_snapshot_reuse_key", lambda pointer: key)
    monkeypatch.setattr(
        recovery_watch, "_fresh_liveness", lambda pointer: (alive, True, False)
    )
    monkeypatch.setattr(
        recovery_watch, "_refresh_snapshot", lambda snapshot, **_k: dict(snapshot)
    )
    monkeypatch.setattr(
        recovery_watch, "_with_stuck_verdict", lambda snapshot, pointer, **_k: snapshot
    )
    computed: list[str] = []

    def compute(pointer, *, rows=None, **_kwargs):
        computed.append(key)
        if rows is not None:
            rows["r-1"] = {"run_id": "r-1", "classification": f"at-{key}"}
        return {
            "process_alive": alive,
            "liveness_proven": True,
            "process_descendant_alive": False,
        }

    monkeypatch.setattr(recovery_watch, "_compute_watch_snapshot", compute)
    return computed


def test_the_classify_stage_hands_on_the_row_it_validated(monkeypatch):
    cache: dict = {}
    pointer = _pointer("r-1")
    computed = _watch(monkeypatch, key="k1", alive=False)
    first: dict = {}
    recovery_watch._watch_snapshot(
        pointer, moment=0.0, stall_seconds=900, cache=cache, rows=first
    )
    assert computed == ["k1"]
    assert first["r-1"] == ("k1", {"run_id": "r-1", "classification": "at-k1"})

    # Unchanged inputs and liveness: the snapshot is served, and so is the row.
    served: dict = {}
    recovery_watch._watch_snapshot(
        pointer, moment=1.0, stall_seconds=900, cache=cache, rows=served
    )
    assert computed == ["k1"]
    assert served["r-1"] == first["r-1"]

    # A moved input reclassifies, and only the new row is handed on.
    computed = _watch(monkeypatch, key="k2", alive=False)
    moved: dict = {}
    recovery_watch._watch_snapshot(
        pointer, moment=2.0, stall_seconds=900, cache=cache, rows=moved
    )
    assert computed == ["k2"]
    assert moved["r-1"] == ("k2", {"run_id": "r-1", "classification": "at-k2"})


def test_a_liveness_change_reclassifies_rather_than_serving_the_row(monkeypatch):
    cache: dict = {}
    pointer = _pointer("r-1")
    _watch(monkeypatch, key="k1", alive=True)
    recovery_watch._watch_snapshot(
        pointer, moment=0.0, stall_seconds=900, cache=cache, rows={}
    )
    computed = _watch(monkeypatch, key="k1", alive=False)
    rows: dict = {}
    recovery_watch._watch_snapshot(
        pointer, moment=1.0, stall_seconds=900, cache=cache, rows=rows
    )
    assert computed == ["k1"]
