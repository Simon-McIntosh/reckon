"""The lander reads its width on every pass, so a changed configuration applies."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from reckon.crew import promotion_requests, runs

RUN_IDS = [f"r-width-{number}" for number in range(6)]


def _queue(run_id: str) -> None:
    runs._write_json(
        runs.pointer_path(run_id),
        {
            "run_id": run_id,
            "repo": "/fixture/repository",
            "role": "implement",
            "project": "width-fixture",
            "session": "width-session",
            "node": {"id": run_id, "role": "implement"},
            "phase": "complete",
        },
    )
    promotion_requests.request_promotion(
        run_id, kind="complete", options={"land": False}
    )


class Holder:
    """An executor that takes a slot for as long as the fixture holds it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started: list[str] = []
        self.release = threading.Event()

    def execute(self, request):
        with self._lock:
            self._started.append(str(request["run_id"]))
        assert self.release.wait(10), "the fixture never released a held slot"
        return {"ok": True, "record": {"commits": []}}

    def started(self) -> list[str]:
        with self._lock:
            return list(self._started)

    def wait_for(self, count: int, timeout: float = 5.0) -> list[str]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            held = self.started()
            if len(held) >= count:
                return held
            time.sleep(0.01)
        return self.started()


def _write_width(yaml_path: Path, width: int | None) -> None:
    """Rewrite the host layer, leaving the width unset when it is ``None``."""
    if width is None:
        yaml_path.write_text("# no promotion block\n")
    else:
        yaml_path.write_text(f"promotion:\n  width: {width}\n")


def _await_running(run_ids: list[str], timeout: float = 5.0) -> None:
    """Wait until the service has marked every launched request running.

    A request still queued when the next pass reads the queue would be offered
    a slot again, so the fixture settles each phase before it measures the next
    width.
    """
    deadline = time.monotonic() + timeout
    phases: dict[str, object] = {}
    while time.monotonic() < deadline:
        phases = {
            run_id: promotion_requests._request_record(
                promotion_requests._request_path(run_id)
            ).get("phase")
            for run_id in run_ids
        }
        if all(phase == promotion_requests.RUNNING for phase in phases.values()):
            return
        time.sleep(0.01)
    raise AssertionError(f"requests never started: {phases}")


@pytest.fixture
def crew_home(tmp_path, monkeypatch):
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "home"))
    yaml_path = tmp_path / "flight.yaml"
    monkeypatch.setenv("RECKON_FLIGHT_CONFIG", str(yaml_path))
    return yaml_path


def test_a_changed_width_applies_at_the_next_pass(crew_home):
    yaml_path = crew_home
    for run_id in RUN_IDS:
        _queue(run_id)
    holder = Holder()
    service = promotion_requests.PromotionService(
        width_source=promotion_requests.service_width, execute=holder.execute
    )
    try:
        _write_width(yaml_path, 2)
        service.tick()
        assert len(holder.wait_for(2)) == 2, "a width of 2 did not hold two slots"
        _await_running(holder.started())

        _write_width(yaml_path, 5)
        service.tick()
        held = holder.wait_for(5)
        assert len(held) == 5, (
            f"the changed width of 5 held {len(held)} slots on the same service"
        )
        _await_running(held)

        _write_width(yaml_path, 1)
        before = holder.started()
        assert service.tick() == [], "a width of 1 started a further promotion"
        time.sleep(0.1)
        assert holder.started() == before, (
            "the lowered width started or stopped a running promotion"
        )
        assert len(holder.started()) == 5, "a running promotion was stopped"
    finally:
        holder.release.set()
        service.begin_drain()
        assert service.wait_for_in_flight(10) == []


def test_the_width_is_answered_from_the_shared_memo(crew_home, monkeypatch):
    """A repeated read reuses the memo, and a cold memo resolves again.

    The width is configuration read on a service that runs for days, so the
    resolved value is kept in the process's shared memo rather than in a cache
    of its own: a clear that every cold read honours must reach this value too,
    or a reader asking for a fresh configuration is answered with the old one.
    """
    from reckon import file_memo, flight

    real = flight.resolve
    calls: list[int] = []

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(flight, "resolve", counting)
    _write_width(crew_home, 4)
    file_memo.clear()
    assert promotion_requests.service_width() == 4
    assert promotion_requests.service_width() == 4
    assert len(calls) == 1, "the second read rebuilt the configuration"
    file_memo.clear()
    assert promotion_requests.service_width() == 4
    assert len(calls) == 2, "a cleared memo did not resolve the configuration again"


def test_a_failed_read_keeps_the_last_readable_width(crew_home, monkeypatch):
    from reckon import file_memo, flight
    from reckon.crew.resumption import SERVICE_PROMOTION_WIDTH

    _write_width(crew_home, 7)
    file_memo.clear()
    assert promotion_requests.service_width() == 7
    _write_width(crew_home, 8)
    file_memo.clear()
    assert promotion_requests.service_width() == 8

    def unreadable(*args, **kwargs):
        raise OSError("the configuration is unreadable this pass")

    monkeypatch.setattr(flight, "resolve", unreadable)
    # The layer is written again, so a reader keyed on its identity must look
    # again and meet the failure rather than answer from a remembered read.
    _write_width(crew_home, 8)
    width = promotion_requests.service_width()
    assert width == 8, (
        f"a failed read replaced the last readable width with {width} "
        f"(the shipped default is {SERVICE_PROMOTION_WIDTH})"
    )
    assert promotion_requests.service_width() == 8, (
        "the failure was remembered instead of retried"
    )


def test_an_unconfigured_service_holds_the_whole_queue(crew_home):
    yaml_path = crew_home
    _write_width(yaml_path, None)
    for run_id in RUN_IDS:
        _queue(run_id)
    holder = Holder()
    service = promotion_requests.PromotionService(
        width_source=promotion_requests.service_width, execute=holder.execute
    )
    try:
        service.tick()
        held = holder.wait_for(len(RUN_IDS))
        assert len(held) == len(RUN_IDS), (
            f"an unconfigured service held {len(held)} of {len(RUN_IDS)} requests"
        )
    finally:
        holder.release.set()
        service.begin_drain()
        assert service.wait_for_in_flight(10) == []
