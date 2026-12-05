"""A settled request past its retention leaves the directory every reader scans.

Settling rewrites a refused request in place so its reason stays readable, and
every reader of the queue globs the live requests directory. Without
retirement that directory holds every refusal the fleet ever settled, and each
tick of the watch, the sweep and the promotion service stats all of them.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from reckon.crew import promotion_requests as requests


def _write(run_id: str, phase: str, **fields) -> Path:
    directory = requests._requests_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{run_id}.json"
    path.write_text(
        json.dumps({"run_id": run_id, "phase": phase, **fields}), encoding="utf-8"
    )
    return path


def _stamp(hours_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()


def test_an_old_settled_request_is_retired_and_others_stay_live() -> None:
    old = _write("r-old", requests.SETTLED, settled_at=_stamp(30))
    recent = _write("r-recent", requests.SETTLED, settled_at=_stamp(1))
    refused = _write("r-refused", requests.REFUSED, finished_at=_stamp(48))
    queued = _write("r-queued", "promotion-requested", requested_at=_stamp(48))

    candidates = [
        path
        for path in (old, recent, refused, queued)
        if requests._settled_past_retention(requests._read(path), path)
    ]
    retired = requests.retire_settled_requests(candidates)

    assert retired == ["r-old"]
    live = sorted(path.name for path in requests._requests_dir().glob("*.json"))
    assert live == ["r-queued.json", "r-recent.json", "r-refused.json"]
    archived = requests._settled_archive_dir() / "r-old.json"
    assert json.loads(archived.read_text())["phase"] == requests.SETTLED


def test_a_settled_request_with_no_settlement_time_is_aged_by_its_file() -> None:
    path = _write("r-unstamped", requests.SETTLED)
    old = time.time() - requests.SETTLED_RETENTION_SECONDS - 60
    import os

    os.utime(path, (old, old))

    assert requests._settled_past_retention(requests._read(path), path)


def test_a_request_filed_again_before_retirement_stays_live() -> None:
    path = _write("r-again", requests.SETTLED, settled_at=_stamp(30))
    candidate = [path]
    _write("r-again", "promotion-requested", requested_at=_stamp(0))

    assert requests.retire_settled_requests(candidate) == []
    assert path.exists()
    assert json.loads(path.read_text())["phase"] == "promotion-requested"


def test_the_service_tick_retires_old_settled_requests() -> None:
    _write("r-tick-old", requests.SETTLED, settled_at=_stamp(30))
    _write("r-tick-recent", requests.SETTLED, settled_at=_stamp(1))

    requests.PromotionService(execute=lambda request: None).tick()

    live = sorted(path.name for path in requests._requests_dir().glob("*.json"))
    assert live == ["r-tick-recent.json"]
    assert (requests._settled_archive_dir() / "r-tick-old.json").exists()


def test_the_queue_report_no_longer_reads_a_retired_request(monkeypatch) -> None:
    for index in range(5):
        _write(f"r-hist-{index}", requests.SETTLED, settled_at=_stamp(30))
    _write("r-open", "promotion-requested", requested_at=_stamp(0))
    requests.retire_settled_requests(
        sorted(requests._requests_dir().glob("r-hist-*.json"))
    )
    read: list[str] = []
    original = requests._request_record

    def counting(path):
        read.append(Path(path).name)
        return original(path)

    monkeypatch.setattr(requests, "_request_record", counting)

    queued = requests._queued_request_records()

    assert [record["run_id"] for _path, record in queued] == ["r-open"]
    assert read == ["r-open.json"]
