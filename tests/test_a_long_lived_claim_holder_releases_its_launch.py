"""A live holder that predates its claim keeps a launch only inside the ceiling.

A door process publishes a launch claim and then outlives every launch it
starts, so a launch it took and never spawned leaves a claim standing for the
door's whole life: no worker record, no stream, no advance of the claim's step,
and a holder that is still alive. The holder's liveness proves the door is
running, not that its launch is still happening, so the claim's step is the
clock the reader uses. Inside the ceiling a live local holder that predates the
claim still keeps the launch; past the ceiling with the step unadvanced the
launch never reached its worker and is released for redispatch whatever process
published the claim.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reckon.crew import (
    dispatch_refusals,
    gc,
    queue_admission,
    recovery,
    recovery_liveness,
    runs,
)

RUN_ID = "r-long-lived-holder"
PROJECT = "sample"

# The ceiling is one hour, expressed as a literal so the case is constructed
# against a revision that does not carry the ceiling constant: the negative
# control then reads the release rule itself rather than a missing name.
CEILING_SECONDS = 3660


def _at(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


@pytest.fixture()
def crew_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A synthesised crew home; the fixture never touches the operator's."""
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "crew"))
    return tmp_path / "crew"


@pytest.fixture()
def holder(monkeypatch: pytest.MonkeyPatch):
    """A live process this host can show began before the claim was registered.

    The process really runs; only its kernel start epoch is stood in, because a
    process old enough to predate a 61-minute-old claim cannot be created inside
    the test. Every other reading — the pid's liveness, the host, the claim's
    age — is the real one.
    """
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        yield process.pid
    finally:
        process.terminate()
        process.wait(timeout=10)


def _launch(step_age_seconds: float, holder_pid: int) -> tuple[dict, float]:
    """A launch at ``claim-published`` whose claim's step is ``step_age_seconds`` old."""
    now = time.time()
    started = now - step_age_seconds
    directory = runs.run_dir(RUN_ID)
    directory.mkdir(parents=True, exist_ok=True)
    runs._write_json(
        directory / "claim.json",
        {
            "run_id": RUN_ID,
            "claim_registered_at": _at(started),
            "holder_pid": holder_pid,
            "holder_host": socket.gethostname(),
            "launched_at": _at(started),
            "step": "claim-published",
            "step_at": _at(started),
        },
    )
    pointer = {
        "run_id": RUN_ID,
        "project": PROJECT,
        "phase": "starting",
        "launch": "cli",
        "created_at": _at(started),
        "attempt_started_at": _at(started),
        "node": {"id": "fixture-long-lived-holder", "role": "implement"},
    }
    runs._write_json(runs.pointer_path(RUN_ID), pointer)
    return pointer, now


def _predates_claim(monkeypatch: pytest.MonkeyPatch, holder_pid: int) -> None:
    """Stand in a start epoch that precedes the claim for the holder process."""

    def _started(pid: int) -> float | None:
        if pid == holder_pid:
            return 1.0
        return original(pid)

    original = gc._process_start_epoch
    monkeypatch.setattr(gc, "_process_start_epoch", _started)


def test_a_claim_step_past_the_ceiling_is_released_whatever_its_holder(
    crew_home: Path, holder: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _predates_claim(monkeypatch, holder)
    pointer, now = _launch(CEILING_SECONDS, holder)

    # The holder is alive and began before the claim: the holder rules alone
    # would keep this launch for ever.
    assert recovery_liveness.process_alive(holder) is True
    assert recovery_liveness._launch_claim_holder_is_alive(pointer) is True

    assert recovery_liveness._stranded_launch(pointer, now_seconds=now) is True
    reading = recovery.classify_pointer(pointer, now_seconds=now)
    assert reading["classification"] == "launch-failed"
    assert "stranded launch" in reading["detail"]

    assert queue_admission._release_stranded_launches([pointer], now_seconds=now) == [
        RUN_ID
    ]
    assert not runs.pointer_path(RUN_ID).exists()
    assert not runs.run_dir(RUN_ID).exists()
    refusal = dispatch_refusals.launch_refusal(RUN_ID)
    assert refusal["reason"] == "launch-span-exceeded"
    assert refusal["step"] == "claim-published"
    assert refusal["holder"]["holder_pid"] == holder


def test_a_claim_step_inside_the_ceiling_keeps_its_pointer(
    crew_home: Path, holder: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _predates_claim(monkeypatch, holder)
    pointer, now = _launch(
        recovery_liveness.STRANDED_LAUNCH_BOUND_SECONDS + 300, holder
    )

    # Past the stranded bound but inside the ceiling, and the holder predates
    # the claim: the launch is still being composed and keeps its pointer.
    assert recovery_liveness._launch_claim_holder_is_alive(pointer) is True
    assert recovery_liveness._stranded_launch(pointer, now_seconds=now) is False
    assert queue_admission._release_stranded_launches([pointer], now_seconds=now) == []
    assert runs.pointer_path(RUN_ID).is_file()
    assert runs.run_dir(RUN_ID).is_dir()
    assert dispatch_refusals.launch_refusal(RUN_ID) is None
