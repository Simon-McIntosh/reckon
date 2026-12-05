"""The pane's coverage cell reports the critical path, not the fleet's activity.

A fleet can read a healthy ``7w`` for a day while every one of those workers
advances a plan the critical path does not run through. The cell exists so a
reader sees that, so its figure is the roadmap's own coverage derivation and is
never counted from the bucket counters beside it. The cases below hold the two
apart: each fixture's coverage disagrees with its working count, which is the
only arrangement in which a renderer reading the cell from the wrong figure
fails — with the two equal, either source prints the same number.

The figure's own derivation counts a plan as covered only when a row's
``process_alive`` is true, never when a transition event says a run was working:
a working run rewrites its manifest only when it finishes, so an event-based
reading calls a whole live fleet absent.
"""

from __future__ import annotations

import re

import pytest

from reckon import roadmap
from reckon.crew import recovery_watch
from reckon.crew import ticker as ticker_module

ESCAPES = re.compile(r"\x1b\[[0-9;]*m")

# One coverage cell as the row prints it: the block's absence marker in place of
# a count while the roadmap's figure is unmeasured, otherwise the count.
COVERAGE_CELL = re.compile(rf"\s*(\d+|{re.escape(ticker_module.DIM_MARKER)})cp")


def _plain(line: str) -> str:
    """The row as its own layout reads it, with any colour removed."""
    return ESCAPES.sub("", line)


def _row(**overrides) -> dict:
    event = {
        # A fleet that is busy, so the working counter is not zero beside the
        # coverage figure.
        "project": "proj",
        "event": "transition",
        "observed_at": "2026-11-23T12:00:00Z",
        "run_id": "r-coverage",
        "node": "n-coverage",
        "from_state": None,
        "to_state": "working",
        "working": 7,
        "reviewing": 0,
        "blocked": 0,
        "promotion": 0,
        "promotion_queued": 0,
        "stuck": 0,
    }
    event.update(overrides)
    return event


@pytest.fixture
def grid():
    """A grid whose columns are its own, so the row is not narrowed to fit."""
    return ticker_module.Ticker(width=180, color=False, model_aliases=())


def _coverage_of(line: str) -> str:
    match = COVERAGE_CELL.search(_plain(line))
    assert match is not None, line
    return match.group(1)


def test_a_busy_fleet_with_a_bare_path_shows_both(grid) -> None:
    """The fixture's two figures differ, and the cell carries the path's.

    Seven runs working with nothing on the critical path is the state the cell
    exists to show. A renderer printing the working count here would pass every
    case where the two agree, so they are held apart and the assertion says
    which one arrived.
    """
    line = grid.render(_row(working=7, critical_path_coverage=0))

    assert " 7w" in _plain(line), line
    assert _coverage_of(line) == "0", line
    assert "7cp" not in _plain(line), line


@pytest.mark.parametrize(("coverage", "working"), [(3, 7), (0, 7), (2, 0)])
def test_the_cell_follows_coverage_whatever_the_fleet_is_doing(
    grid, coverage: int, working: int
) -> None:
    """Coverage and the working count move independently on the row."""
    line = grid.render(_row(working=working, critical_path_coverage=coverage))

    assert _coverage_of(line) == str(coverage), line


def test_an_unmeasured_coverage_is_a_dash_and_not_a_zero(grid) -> None:
    """A figure nobody derived is drawn as absent, never as a measured zero."""
    line = grid.render(_row())

    assert _coverage_of(line) == ticker_module.DIM_MARKER, line


def test_the_derivation_covers_a_plan_only_through_a_live_process() -> None:
    """A dead run and a run targeting no plan both leave a plan uncovered."""
    live_rows = [
        {"run_id": "r-alive", "plan": "a", "process_alive": True},
        {"run_id": "r-dead", "plan": "b", "process_alive": False},
        {"run_id": "r-unknown", "plan": "b", "process_alive": None},
        {"run_id": "r-planless", "plan": "", "process_alive": True},
    ]

    coverage, uncovered = roadmap.path_coverage(["a", "b"], 10.0, live_rows)

    assert coverage["plans"] == 2
    assert coverage["covered_plans"] == 1
    assert coverage["live_runs"] == 1
    assert coverage["runs"] == [{"run_id": "r-alive", "plan": "a"}]
    assert uncovered == 5.0


def test_the_row_reports_the_figure_the_derivation_returns(grid) -> None:
    """The cell's value is the derivation's own output for the same fleet.

    The rows are all alive and all off the path, so the derivation answers zero
    while the fleet works seven: the row's coverage cell has to arrive from that
    call rather than from the buckets printed beside it.
    """
    live_rows = [
        {"run_id": f"r-off-path-{index}", "plan": "off-path", "process_alive": True}
        for index in range(7)
    ]
    coverage, _uncovered = roadmap.path_coverage(["on-path"], 4.0, live_rows)
    assert coverage["live_runs"] == 0

    line = grid.render(_row(working=7, critical_path_coverage=coverage["live_runs"]))

    assert " 7w" in _plain(line), line
    assert _coverage_of(line) == "0", line


def _snapshot_store(monkeypatch, tmp_path):
    """Point the snapshot store at a temporary runtime and crew home."""
    from reckon import roadmap_snapshot

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "home"))
    docs = tmp_path / "docs"
    docs.mkdir()
    return roadmap_snapshot, docs


def test_the_figure_comes_from_the_freshest_composition_that_derived_it(
    monkeypatch, tmp_path
) -> None:
    """A summary projection stored later does not shadow the derived figure.

    Compositions are filed per request shape, so the newest record can be a
    projection that carries no critical path at all, while an earlier one
    derived it. The figure is a fact about the plan graph rather than about the
    request that asked for it, so the newest record that derived it answers.
    """
    roadmap_snapshot, docs = _snapshot_store(monkeypatch, tmp_path)

    roadmap_snapshot.roadmap_snapshot_store(
        "proj",
        docs,
        "k-derived",
        {"critical_path": {"coverage": {"live_runs": 4}}},
        shape={"view": "detail"},
    )
    roadmap_snapshot.roadmap_snapshot_store(
        "proj",
        docs,
        "k-projection",
        {"ok": True, "pending_work": []},
        shape={"view": "summary"},
    )

    assert roadmap_snapshot.roadmap_snapshot_coverage("proj", docs) == 4


def test_the_newest_derived_composition_wins(monkeypatch, tmp_path) -> None:
    """Two compositions that both derived the figure answer with the newer."""
    roadmap_snapshot, docs = _snapshot_store(monkeypatch, tmp_path)

    roadmap_snapshot.roadmap_snapshot_store(
        "proj",
        docs,
        "k-old",
        {"critical_path": {"coverage": {"live_runs": 2}}},
        shape={"view": "detail"},
    )
    roadmap_snapshot.roadmap_snapshot_store(
        "proj",
        docs,
        "k-new",
        {"critical_path": {"coverage": {"live_runs": 5}}},
        shape={"view": "detail", "max_paths": 9},
    )

    assert roadmap_snapshot.roadmap_snapshot_coverage("proj", docs) == 5


def test_no_derived_composition_is_no_figure(monkeypatch, tmp_path) -> None:
    """A store holding no derived coverage answers None, never a zero."""
    roadmap_snapshot, docs = _snapshot_store(monkeypatch, tmp_path)

    roadmap_snapshot.roadmap_snapshot_store(
        "proj", docs, "k-projection", {"ok": True}, shape={"view": "summary"}
    )

    assert roadmap_snapshot.roadmap_snapshot_coverage("proj", docs) is None


def test_the_pane_reads_the_published_coverage(monkeypatch, tmp_path) -> None:
    """The watcher's reader takes the figure from the roadmap's own snapshot.

    Composing a roadmap on every transition pass would cost the store the whole
    plan graph each tick, so the reader consumes the composition the roadmap
    published. A published zero is what it reads back, and the fixture's fleet is
    working, so a reader measuring the fleet would not answer zero here.
    """
    from reckon import _store, roadmap_snapshot

    docs = tmp_path / "docs"
    docs.mkdir()
    monkeypatch.setattr(_store, "_docs_dir_for_project", lambda _project: docs)
    monkeypatch.setattr(roadmap_snapshot, "roadmap_snapshot_coverage", lambda _p, _d: 0)

    assert recovery_watch._critical_path_coverage("proj") == 0


def test_a_project_with_no_docs_root_is_no_figure(monkeypatch) -> None:
    """A project this host cannot locate has no composition to read."""
    from reckon import _store

    monkeypatch.setattr(_store, "_docs_dir_for_project", lambda _project: None)

    assert recovery_watch._critical_path_coverage("proj") is None
