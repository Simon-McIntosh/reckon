"""A moved report item whose target is gone reads as already gone.

A dry run over a reports store must account for every item it walks, not only
the ones it would expire. A moved item — a symlink into a staging root — whose
copy has since been cleared has nothing left to keep or expire, so it is
reported in that state whatever else would otherwise keep it, a citation from a
plan document included. Without that judgement the item reads as retained and
the store's own account of what remains is wrong.

Every case runs against a synthetic crew home and a mounted synthetic project;
the operator's real store is read before and after so an escaped write fails the
case rather than reaching a live fleet.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew.routing import _run_report_trees
from reckon.crew.runs import reports_dir
from tests.conftest import real_store_home, real_store_is_not_a_fixture_target

PROJECT = "report-gone-probe"
THE_CITING_PLAN = "a-plan-that-cites-the-moved-item"
NOW = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)


def _doc(docs: Path, slug: str, body: str) -> Path:
    path = docs / "plans" / f"{slug}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        '<meta name="reckon-type" content="plan">'
        f'<meta name="plan-slug" content="{slug}">'
        '<meta name="plan-status" content="active">'
        f"<title>{slug}</title></head><body>{body}</body></html>"
    )
    return path


def _age(path: Path, days: int) -> None:
    stamp = (NOW - timedelta(days=days)).timestamp()
    if path.is_dir():
        for entry in sorted(path.rglob("*"), reverse=True):
            os.utime(entry, (stamp, stamp), follow_symlinks=False)
    os.utime(path, (stamp, stamp), follow_symlinks=False)


def _clear(path: Path) -> None:
    """Remove a moved folder's contents and then the folder itself."""
    for entry in sorted(path.rglob("*"), reverse=True):
        entry.unlink()
    path.rmdir()


@pytest.fixture()
def store(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    docs = tmp_path / "probe-repo" / "docs"
    docs.mkdir(parents=True)
    (docs / ".reckon").mkdir()
    (docs / ".reckon" / "project-state-migration.json").write_text(
        json.dumps({"status": "complete", "format": "distributed"})
    )

    staging_root = tmp_path / "work" / "staging"
    staging_root.mkdir(parents=True)
    flight_yaml = docs / "state" / PROJECT / "flight.yaml"
    flight_yaml.parent.mkdir(parents=True)
    flight_yaml.write_text(f"reports:\n  staging_root: {staging_root}\n")

    mounts = tmp_path / "mounts.json"
    mounts.write_text(json.dumps({PROJECT: str(docs)}))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(mounts))
    monkeypatch.setattr("reckon.ledger.runs", lambda *a, **k: [])

    reports = reports_dir() / PROJECT
    reports.mkdir(parents=True)
    return {
        "home": home,
        "docs": docs,
        "reports": reports,
        "staging_root": staging_root,
    }


def _sweep(
    *,
    apply: bool,
    verdicts: list | None = None,
    skipped: list | None = None,
    roots: dict | None = None,
):
    return _run_report_trees(
        project=PROJECT,
        apply=apply,
        now=NOW,
        run_id=None,
        live_ids=set(),
        ledgered=set(),
        retention_days=30,
        verdict_rows=verdicts,
        skipped_projects=skipped,
        staging_roots=roots,
    )


def _verdicts(*, roots: dict | None = None) -> list[dict]:
    rows: list[dict] = []
    _sweep(apply=False, verdicts=rows, roots=roots)
    return rows


def test_a_cited_moved_item_with_no_target_is_reported_already_gone(store):
    target = store["staging_root"] / "cited-and-cleared"
    target.mkdir(parents=True)
    (target / "trace.svg").write_text("<svg>trace</svg>\n")
    _age(target, 40)
    link = store["reports"] / "cited-and-cleared"
    link.symlink_to(target)
    # The plan cites the item, which would keep it while its copy existed.
    _doc(store["docs"], THE_CITING_PLAN, f'<img src="{link}/trace.svg">')
    # The copy is cleared after the link was made: the moved item is now gone.
    _clear(target)

    rows = {row["item"]: row for row in _verdicts()}

    assert link.is_symlink(), "the link itself is left in place"
    assert rows["cited-and-cleared"]["verdict"] == "already-gone"
    assert "no longer exists" in rows["cited-and-cleared"]["reason"]

    applied = _sweep(apply=True)
    assert not any(row["removed"] for row in applied), (
        "a link with no target is never removed"
    )


def test_every_item_walked_carries_one_verdict(store):
    kept_target = store["staging_root"] / "moved-and-present"
    kept_target.mkdir(parents=True)
    (kept_target / "trace.svg").write_text("<svg>trace</svg>\n")
    _age(kept_target, 5)
    (store["reports"] / "moved-and-present").symlink_to(kept_target)

    old = store["reports"] / "plain-old-item"
    old.mkdir()
    (old / "trace.svg").write_text("<svg>trace</svg>\n")
    _age(old, 31)

    by_item = {row["item"]: row["verdict"] for row in _verdicts()}

    assert by_item == {
        "moved-and-present": "kept",
        "plain-old-item": "expiring",
    }


def test_the_store_summary_counts_every_verdict(store):
    from reckon.crew import gc as gc_module

    present = store["staging_root"] / "present-item"
    present.mkdir(parents=True)
    (present / "blob.bin").write_bytes(b"x" * 1000)
    _age(present, 3)
    (store["reports"] / "present-item").symlink_to(present)

    cleared = store["staging_root"] / "cleared-item"
    cleared.mkdir(parents=True)
    (cleared / "blob.bin").write_bytes(b"x" * 3000)
    _age(cleared, 3)
    (store["reports"] / "cleared-item").symlink_to(cleared)
    _clear(cleared)

    old = store["reports"] / "old-item"
    old.mkdir()
    (old / "blob.bin").write_bytes(b"x" * 500)
    _age(old, 40)

    verdicts: list[dict] = []
    skipped: list[dict] = []
    _sweep(apply=False, verdicts=verdicts, skipped=skipped)
    summary = gc_module._report_store_summary(verdicts, skipped)

    assert summary["items"] == 3
    assert summary["already_gone"] == 1
    assert summary["expiring"] == 1
    assert summary["kept"] == 1
    assert summary["bytes"] == 1000 + 500, "a gone target contributes no bytes"
    assert summary["home_bytes"] == 500
    assert summary["projects"][PROJECT]["items"] == 3


def test_a_supplied_staging_root_is_what_permits_a_moved_folder(store):
    """A project that declares no root leaves its moved folders alone; a
    supplied one judges them, so the override decides rather than decorates."""
    (store["docs"] / "state" / PROJECT / "flight.yaml").unlink()

    target = store["staging_root"] / "old-moved-item"
    target.mkdir(parents=True)
    (target / "trace.svg").write_text("<svg>trace</svg>\n")
    _age(target, 40)
    link = store["reports"] / "old-moved-item"
    link.symlink_to(target)

    undeclared = {row["item"]: row for row in _verdicts()}
    assert undeclared["old-moved-item"]["verdict"] == "kept"
    assert "outside the permitted roots" in undeclared["old-moved-item"]["reason"]

    supplied = {
        row["item"]: row
        for row in _verdicts(roots={PROJECT: str(store["staging_root"])})
    }
    assert supplied["old-moved-item"]["verdict"] == "expiring"
    assert supplied["old-moved-item"]["removed"] is False
    assert link.is_symlink(), "a dry run leaves the link where it was"


def test_the_real_crew_home_is_untouched(store):
    """A dry run in the synthetic home leaves the operator's own store alone."""
    real_store_is_not_a_fixture_target(store["home"])
    real_project = real_store_home() / "crew" / "reports" / PROJECT

    def _listing() -> list[str]:
        if not real_project.is_dir():
            return []
        return sorted(str(path) for path in real_project.rglob("*"))

    before = _listing()

    target = store["staging_root"] / "probe"
    target.mkdir(parents=True)
    (target / "trace.svg").write_text("<svg>trace</svg>\n")
    _age(target, 40)
    (store["reports"] / "probe").symlink_to(target)

    _sweep(apply=True)

    assert _listing() == before
