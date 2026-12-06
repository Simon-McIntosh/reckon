"""The admit service's memory stays bounded however many passes it has made.

A pass decodes every live pointer and the run documents behind it, then frees
them. The allocator keeps the emptied arenas for the next request, so a
long-lived service's resident set tracked the largest pass it had ever run
rather than the memory it still held: measured at 22.1 GB after three and a
half hours. The service now hands a pass's freed pages back and records the
resident figure on every pass reading, including a pass over a lane with
nothing queued.

Both properties are measured on the service's own process and its own reading,
because both are about what a *later* pass pays for an *earlier* one.
"""

from __future__ import annotations

import json
import socket
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reckon import file_memo
from reckon.crew import obligations, runs
from reckon.crew.admission import service


def resident_bytes() -> int:
    """This process's resident set size, read from its own ``/proc`` record."""
    with open("/proc/self/status", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    raise RuntimeError("this kernel does not report VmRSS")


def _write_pointers(count: int, *, generation: int) -> None:
    """Write ``count`` live pointers whose records move with the generation.

    The fleet's population is held constant at 2,000 runs while each pass
    rewrites their records, as a live fleet's records move between passes.
    Memory that follows the live population is expected and is not what this
    case bounds; what it bounds is memory a later pass pays for an earlier
    pass's work. The brief gives each record the size a real one carries.
    """
    live = runs.live_dir()
    live.mkdir(parents=True, exist_ok=True)
    moment = datetime.now(tz=UTC).isoformat()
    for index in range(count):
        run_id = f"r-memory-{index:04d}"
        (live / f"{run_id}.json").write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "project": f"project-{index % 4}",
                    "session": f"session-{index % 9}",
                    "phase": "working",
                    "backend": "clive",
                    "created_at": moment,
                    "observed_at": moment,
                    "generation": generation,
                    "launcher_host": socket.gethostname(),
                    "brief": "x" * (4 * 1024),
                    "node": {
                        "id": run_id,
                        "plan": "fixture",
                        "section": "delivery",
                    },
                }
            ),
            encoding="utf-8",
        )


def _run_pass() -> dict[str, object]:
    return service.admit_until_stopped(lane="clive", once=True)


@pytest.fixture()
def crew_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temporary crew home, so no pass reads the fleet's own pointers."""
    (tmp_path / "mounts.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(tmp_path / "mounts.json"))
    return tmp_path / "home"


# Fifty passes over two thousand records take four to five minutes on a debug
# node, at the suite's 300 s default bound, so a pass a second slower reads as a
# failure. The case states its own bound, about three times what it takes.
@pytest.mark.timeout(900)
def test_resident_memory_is_flat_across_fifty_passes(crew_home: Path) -> None:
    after_five = 0
    after_fifty = 0
    for index in range(1, 51):
        _write_pointers(2000, generation=index)
        _run_pass()
        if index == 5:
            after_five = resident_bytes()
        after_fifty = resident_bytes()
    assert after_five > 0
    assert after_fifty <= after_five * 1.10, (
        f"resident memory grew from {after_five} B after 5 passes to "
        f"{after_fifty} B after 50"
    )


def test_a_hundred_passes_over_a_working_fleet_stay_under_the_bound(
    crew_home: Path,
) -> None:
    """The service's own duration: 100 passes with a working fleet queued.

    A service runs for days, so the reading that matters is the one a
    hundredth pass writes rather than the second. The fleet here is small but
    working — 30 live pointers, their records rewritten as a live fleet's are
    — so the case measures the pass loop at the length the service actually
    reaches, not the pass count of a fixture that has barely started.
    """
    for index in range(1, 101):
        _write_pointers(30, generation=index)
        _run_pass()
    log = runs.crew_home() / service._verdicts.ADMISSION_VERDICT_LOG
    readings = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(readings) == 100, len(readings)
    last = readings[-1]
    process = resident_bytes()
    assert abs(last["resident_bytes"] - process) <= process * 0.10, (
        f"the hundredth reading says {last['resident_bytes']} B resident while "
        f"this process's own /proc record says {process} B"
    )
    assert last["resident_bytes"] < service.ADMIT_MEMORY_BOUND_BYTES


def test_an_unreadable_resident_record_is_not_a_measured_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader that cannot open ``/proc`` reports nothing, not zero bytes."""
    real_open = open

    def unreadable(path: object, *args: object, **kwargs: object) -> object:
        if str(path) == "/proc/self/status":
            raise OSError("no such record")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", unreadable)
    assert service.resident_bytes() is None


def test_an_idle_pass_writes_a_reading_carrying_its_memory(crew_home: Path) -> None:
    assert not runs.live_dir().exists() or not any(runs.live_dir().glob("*.json"))
    _run_pass()
    log = runs.crew_home() / service._verdicts.ADMISSION_VERDICT_LOG
    readings = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(readings) == 1, readings
    reading = readings[0]
    process = resident_bytes()
    assert reading["pointers"] == []
    assert abs(reading["resident_bytes"] - process) <= process * 0.10, (
        f"the reading says {reading['resident_bytes']} B resident while this "
        f"process's own /proc record says {process} B"
    )
    assert reading["memory_bound_bytes"] == service.ADMIT_MEMORY_BOUND_BYTES


def test_a_pass_under_the_bound_keeps_the_parse_memo(
    crew_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_pointers(50, generation=1)
    file_memo.clear()
    monkeypatch.setattr(service, "ADMIT_MEMORY_BOUND_BYTES", 1 << 62)
    _run_pass()
    assert file_memo.memo_entries() > 0


def test_a_pass_over_the_bound_drops_the_parse_memo(
    crew_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_pointers(50, generation=1)
    file_memo.clear()
    monkeypatch.setattr(service, "ADMIT_MEMORY_BOUND_BYTES", 1)
    _run_pass()
    assert file_memo.memo_entries() == 0


def test_a_retirement_stays_readable_across_idle_passes(crew_home: Path) -> None:
    log = runs.crew_home() / service._verdicts.ADMISSION_VERDICT_LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    retirement = {"run_id": "r-retired", "session": "s-1", "project": "p-1"}
    lines = [json.dumps({"retired": [retirement]})]
    lines += [json.dumps({"retired": []}) for _ in range(3)]
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert obligations.recent_upstream_retirements() == [retirement]
