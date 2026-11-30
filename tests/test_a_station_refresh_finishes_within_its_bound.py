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

from reckon.crew import review_records, station, station_store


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
