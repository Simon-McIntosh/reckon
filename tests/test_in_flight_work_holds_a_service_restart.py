"""A service's in-flight work holds off its restart until it finishes.

The admission service runs promotions on threads that outlive the pass that
started them, so its pass lock is free between passes while a promotion is
still measuring. The supervisor restarted the copy whenever the pass lock was
free and the code had moved, which cut off every landing whose measurement
outlasted a reload window: the next copy started the measurement again from
nothing, so a seventy-minute measurement could never finish on a thirty-minute
reload cycle. The service now publishes the work it has running, and the
supervisor waits for that work, without requesting a boundary, so the copy
keeps serving passes on its old code until the last piece ends.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from reckon.crew import fleet_supervisor, promotion_requests, runs
from reckon.crew.promotion_requests import PromotionService


def _manager(tmp_path: Path) -> fleet_supervisor.DeclaredServices:
    return fleet_supervisor.DeclaredServices(tmp_path)


def _work(tmp_path: Path, **fields) -> Path:
    record = {
        "pid": os.getpid(),
        "started": time.monotonic(),
        "bound": 3600.0,
        "count": 1,
        **fields,
    }
    path = tmp_path / "demo.pass.work"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def test_published_work_holds_the_restart_without_a_boundary(tmp_path):
    _work(tmp_path)
    assert _manager(tmp_path)._pass_allows_restart("demo", os.getpid()) is False
    # No boundary was requested, so the copy goes on entering passes.
    assert not (tmp_path / "demo.pass.reload").exists()


def test_with_no_work_the_restart_proceeds_as_before(tmp_path):
    assert _manager(tmp_path)._pass_allows_restart("demo", os.getpid()) is True
    assert (tmp_path / "demo.pass.reload").exists()


@pytest.mark.parametrize(
    "fields",
    [
        {"count": 0},  # nothing running
        {"pid": 1},  # another process's record
        {"started": time.monotonic() - 7200.0},  # past its bound
    ],
)
def test_work_that_cannot_hold_does_not(tmp_path, fields):
    _work(tmp_path, **fields)
    assert _manager(tmp_path)._pass_allows_restart("demo", os.getpid()) is True


def test_an_unreadable_work_record_does_not_hold(tmp_path):
    (tmp_path / "demo.pass.work").write_text("{", encoding="utf-8")
    assert _manager(tmp_path)._pass_allows_restart("demo", os.getpid()) is True


def test_the_promotion_service_publishes_its_running_work(tmp_path, monkeypatch):
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "crew"))
    pass_path = tmp_path / "admission.pass"
    monkeypatch.setenv(fleet_supervisor.SERVICE_PASS_PATH_ENV, str(pass_path))
    work = pass_path.with_suffix(".pass.work")
    runs._write_json(
        runs.pointer_path("run-a"),
        {"run_id": "run-a", "phase": "complete", "project": "proj", "session": "s"},
    )
    promotion_requests.request_promotion("run-a")
    started = threading.Event()
    release = threading.Event()
    seen: list[dict] = []

    def execute(request):
        started.set()
        seen.append(json.loads(work.read_text(encoding="utf-8")))
        assert release.wait(10)
        return {"ok": True, "promoted": True, "commits": []}

    service = PromotionService(width=1, execute=execute)
    assert service.tick() == ["run-a"]
    assert started.wait(10)
    assert service.in_flight()
    release.set()
    service.settle(10)
    assert seen and seen[0]["pid"] == os.getpid() and seen[0]["count"] == 1
    # The record goes once the last promotion ends, which releases the restart.
    assert not work.exists()
    assert not service.in_flight()
