"""A pass that ends over its memory bound names what a reader can act on.

The admission service publishes its resident set beside the bound it holds
itself to on every pass row, and a service that went from 0.07 GB to 6.1 GB in
its first hour was measurable but not diagnosable: nothing in the row said which
data the pass kept, so the overrun could not be traced from the log alone.

A row that ends above the bound now names the largest stores the process still
holds, each with the bytes it holds, and the release it then runs drops them.
The checks are the ones the plan's done-when names: a pass that retains a
structure larger than a lowered bound writes a row naming that structure with
its size, and a pass inside the bound writes no holder.

The crew home is synthesised, so nothing here reads or writes the operator's.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon.crew import section_obligations
from reckon.crew.admission import service, shared

#: The planted plan state's size. It must be large enough that the census ranks
#: it first against whatever else a module import holds.
PLANTED_BYTES = 6 * 1024 * 1024


@pytest.fixture()
def crew_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A synthesised config home, so the pass writes its log under it."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    home = config_home / "crew"
    home.mkdir()
    section_obligations.clear_plan_reads()
    yield home
    section_obligations.clear_plan_reads()


def _plant_a_large_plan_state() -> int:
    """Hold one parsed plan far larger than anything else the pass retains.

    The store is the real one the pass fills, populated the way its reader
    populates it, so the row names a store the service actually keeps rather
    than a structure the test injected only to be found.
    """
    state = {
        "sections": [
            # A distinct object per section: a repeated constant expression is
            # one shared string, which would plant kilobytes rather than the
            # megabytes this structure stands for.
            {"id": f"s{index}", "text": f"{index:08d}" + "x" * (4096 - 8)}
            for index in range(PLANTED_BYTES // 4096)
        ]
    }
    store = section_obligations._PlanReads()
    store.reads["/repo/docs/plans/planted.html"] = section_obligations._PlanRead(
        directory_identity=None,
        file_signature=None,
        state=state,
        version=1,
    )
    section_obligations._PLAN_READS[("planted", "/repo")] = store
    return PLANTED_BYTES


def _run_one_pass(monkeypatch: pytest.MonkeyPatch) -> dict:
    """One real bounded pass, with the launch decision itself left out."""

    def admit_once(**_options):
        return {"verdicts": [], "launched": []}

    monkeypatch.setattr(service._selection, "admit_once", admit_once)
    return service.admit_until_stopped(
        once=True,
        lander=lambda: {"landed": [], "skipped": [], "obligations": []},
    )


def _last_logged_row(home: Path) -> dict:
    log = home / shared.ADMISSION_VERDICT_LOG
    lines = [line for line in log.read_text(encoding="utf-8").splitlines() if line]
    assert lines, f"no pass row was written to {log}"
    return json.loads(lines[-1])


def test_an_over_bound_pass_names_the_largest_data_it_holds(
    crew_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planted = _plant_a_large_plan_state()
    monkeypatch.setenv("RECKON_ADMIT_MEMORY_BOUND_BYTES", "1")

    _run_one_pass(monkeypatch)
    row = _last_logged_row(crew_home)

    holders = row.get("retained_holders") and {
        holder["name"]: int(holder["bytes"]) for holder in row["retained_holders"]
    }
    assert holders, row
    assert "plan reads" in holders, row
    assert holders["plan reads"] >= planted, row
    assert row["resident_bytes"] > row["memory_bound_bytes"]
    # What no store accounts for is named as a remainder, so a figure far above
    # the holders reads as "not retained data" rather than vanishing.
    named = sum(int(holder["bytes"]) for holder in row["retained_holders"])
    assert row["resident_unattributed_bytes"] == max(
        0, row["memory_release"]["before_bytes"] - named
    ), row
    # The release the row reports dropped the store it named: the pass does not
    # report a figure it cannot account for while keeping it.
    assert section_obligations.plan_reads_snapshot() == []
    dropped = {entry["name"] for entry in row["memory_release"]["dropped"]}
    assert "plan reads" in dropped, row["memory_release"]


def test_a_pass_inside_the_bound_names_no_holder(
    crew_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _plant_a_large_plan_state()
    monkeypatch.setenv("RECKON_ADMIT_MEMORY_BOUND_BYTES", str(10**12))

    _run_one_pass(monkeypatch)
    row = _last_logged_row(crew_home)

    assert row["resident_bytes"] <= row["memory_bound_bytes"]
    assert row["retained_holders"] == [], row
    assert row["memory_release"] is None
    assert row["resident_unattributed_bytes"] is None
    # Inside the bound the store is kept: it is the cache that saves re-parsing.
    assert section_obligations.plan_reads_snapshot() != []
