"""A refresh names the project and read it overruns in, and pays the store root once.

The station's per-project refresh reads the review store once per run it judges,
and each read proved the directory indexable: resolve the staging root, then
``realpath`` both the root and the store directory, on every record. The review
index keeps a resolved root per configured home and answers a directory already
spelled under it lexically, so a refresh pays one ``realpath`` for the store
rather than one per record.

The stage also has to say what it is doing while it runs. When a refresh passes
its bound it reports the project whose work it is in and the read it has not
finished, so a station that overruns names its work instead of going silent.

These cases pin both mechanisms: the staging root is resolved once across many
record reads, a repeated read within a tick does not re-prove indexability, and
a stage forced past its bound publishes the project and read it is inside.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from reckon import run_store
from reckon.crew import promotion_requests, review_records, station, station_store


def _staging_store(home: Path) -> Path:
    directory = home / "crew" / "reviews" / "proj" / "run-1"
    directory.mkdir(parents=True)
    (directory / "r-001.json").write_text(
        json.dumps({"reviewed_run_id": "r-001", "verdict": "ok"}), encoding="utf-8"
    )
    return directory


def test_the_staging_root_is_resolved_once_across_record_reads(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    directory = _staging_store(home).resolve()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setattr(review_records, "_STAGING_ROOTS", {}, raising=False)

    resolves = {"n": 0}
    real_resolve = Path.resolve

    def counting_resolve(self, *args, **kwargs):
        resolves["n"] += 1
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counting_resolve)

    assert review_records._indexable(directory)
    after_first = resolves["n"]
    for _ in range(50):
        assert review_records._indexable(directory)
    # Every later read is answered from the cached root: no further realpath.
    assert resolves["n"] == after_first


def test_a_directory_outside_the_store_is_not_indexable(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _staging_store(home)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setattr(review_records, "_STAGING_ROOTS", {}, raising=False)

    assert not review_records._indexable(elsewhere)


def test_a_repeated_read_within_a_tick_does_not_reprove_indexability(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    directory = _staging_store(home).resolve()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setattr(review_records, "_STAGING_ROOTS", {}, raising=False)

    probes = {"n": 0}
    real_indexable = review_records._indexable

    def counting_indexable(path: Path) -> bool:
        probes["n"] += 1
        return real_indexable(path)

    monkeypatch.setattr(review_records, "_indexable", counting_indexable)

    with review_records.review_store_tick():
        first = review_records.store_index_document(directory)
        after_first = probes["n"]
        for _ in range(20):
            assert review_records.store_index_document(directory) is first
        assert probes["n"] == after_first


def test_a_stage_past_its_bound_reports_its_project_and_read(tmp_path) -> None:
    root = tmp_path / "station"
    store = station_store.StationStore(root)
    watcher = getattr(station, "_StageProgressWatch", None)
    assert watcher is not None, "the station has no overrun watch to report with"
    watch = watcher(
        root,
        store.guard,
        stage="per-project-refresh",
        bound_seconds=0.0,
        started=time.monotonic() - 5.0,
        poll_seconds=0.01,
        repeat_seconds=0.01,
    )
    watch.note("reckon", "review-index")
    watch.start()
    try:
        record = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            raw = store.station_value("tick_progress")
            if raw:
                record = json.loads(raw)
                break
            time.sleep(0.02)
    finally:
        watch.stop()
    assert record is not None, "the overrun published no progress record"
    assert record["stage"] == "per-project-refresh"
    assert record["project"] == "reckon"
    assert record["read"] == "review-index"
    assert record["elapsed_seconds"] >= 5.0


def _queue_home(home: Path, count: int = 12) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    directory = home / "crew" / "promotion-requests"
    directory.mkdir(parents=True)
    for index in range(count):
        (directory / f"r-20261130T00000{index:02d}-queued.json").write_text(
            json.dumps(
                {
                    "run_id": f"r-20261130T00000{index:02d}-queued",
                    "project": "reckon",
                    "session": "reckon-session",
                    "phase": promotion_requests.REQUESTED,
                    "request_id": f"id-{index}",
                    "priority_override": 0,
                }
            ),
            encoding="utf-8",
        )
    return directory


def test_a_pass_takes_the_store_stamp_once_across_every_pointer(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One pass judges many run ids, and each judgement asked for the stamp."""
    target = tmp_path / "run_store.db"
    target.write_bytes(b"")
    stamps = {"n": 0}
    real_token = run_store.change_token

    def counting_token(path=None):
        stamps["n"] += 1
        return real_token(path)

    monkeypatch.setattr(run_store, "change_token", counting_token)

    with run_store.one_store_stamp():
        first = run_store._reader_change_token(target)
        for _ in range(20):
            assert run_store._reader_change_token(target) == first
    assert stamps["n"] == 1

    # Outside a pass each question reads the token itself, so a caller that
    # needs the store as it stands now is not served a pass's reading.
    run_store._reader_change_token(target)
    assert stamps["n"] == 2

    # A write this process makes inside the pass clears it for the reads after.
    with run_store.one_store_stamp():
        run_store._reader_change_token(target)
        run_store._forget_reader_tokens(target)
        run_store._reader_change_token(target)
    assert stamps["n"] == 4


def test_a_pass_reads_the_request_queue_once_across_its_sessions(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fleet's delivery summary asks for the queue once per session."""
    home = tmp_path / "home"
    directory = _queue_home(home)
    monkeypatch.setenv("RECKON_HOME", str(home))

    judged = {"n": 0}
    real_record = promotion_requests._request_record

    def counting_record(path):
        judged["n"] += 1
        return real_record(path)

    monkeypatch.setattr(promotion_requests, "_request_record", counting_record)

    listed = len(list(directory.glob("*.json")))
    with promotion_requests.one_request_reading():
        for _ in range(4):
            assert promotion_requests._queued_request_records()
    assert judged["n"] == listed

    # Outside a pass every ask judges the directory again: the reading is the
    # pass's, not a process-wide cache.
    promotion_requests._queued_request_records()
    assert judged["n"] == listed * 2


def test_a_pass_resolves_the_config_home_once(tmp_path, monkeypatch):
    """Every run-scoped path asks for the home; a pass answers once."""
    from reckon import _store
    from reckon.crew.run_paths import crew_home

    monkeypatch.delenv("RECKON_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / ".config" / "reckon").mkdir(parents=True)

    probes = {"n": 0}
    real_exists = Path.exists

    def counting_exists(self, *args, **kwargs):
        probes["n"] += 1
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", counting_exists)

    with _store.one_home_reading():
        first = crew_home()
        for _ in range(50):
            assert crew_home() == first
    assert probes["n"] == 1, "the pass re-resolved the home inside its block"

    # Outside the block each ask resolves again, so a caller that needs the
    # home as it stands now is not served a pass's reading.
    crew_home()
    assert probes["n"] == 2


def test_the_lifecycle_index_agrees_with_comparing_every_pair():
    """The indexed answer is the pairwise answer, without the population
    being offered to each record."""
    import random

    from reckon.crew import review_lifecycle as rl

    random.seed(11)
    population = []
    for index in range(60):
        population.append(
            {
                "reviewed_run_id": f"run-{index % 7}",
                "rubric": "figure" if index % 5 == 0 else "",
                "dispatched_at": f"2026-11-{1 + index % 20:02d}T00:00:00Z",
                "review_path": f"r-{index}.json",
            }
        )
    newest = rl._newest_orders(population, rl._run_subject, rl._dispatch_time)

    for record in population:
        subject = rl._run_subject(record)
        order = rl._dispatch_time(record)
        pairwise = rl.lifecycle(record, later_records=tuple(population))
        indexed = rl.lifecycle(
            record, later_exists=newest.get(subject, order) > order
        )
        assert indexed == pairwise

    # The indexed arm never walks the population it is given: an iterator
    # that raises when read is offered and the answer still comes back.
    def poison():
        raise AssertionError("the indexed derivation walked the population")
        yield  # pragma: no cover
    for record in population:
        assert (
            rl.lifecycle(record, later_exists=True, later_records=poison())
            == rl.SUPERSEDED
        )
