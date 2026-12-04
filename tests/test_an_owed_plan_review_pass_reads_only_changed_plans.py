"""An unchanged sweep decides the owed-review footprint from cheap stamps.

The owed-plan-review gate runs on every resumption sweep. It already skipped a
pass whose footprint was unchanged, but building the footprint itself stated
every plan file and listed every review-record name on each sweep, whether or
not anything had moved. On shared storage each of those readings is a metadata
round trip; on a busy node they are a material share of the sweep.

The footprint now reuses the plan-edit reading it took while the project's
plan-write generation and its docs tree's directory identity are unchanged, and
answers the review-store reading while the directories that hold the records
are unchanged. This test drives the gate over a temporary project and counts
what a sweep must stop paying: os.stat calls whose target is an entry of the
plans directory, and directory listings of the review store.

Three cases:

* two sweeps over nothing changed, where the second states no plan file, lists
  no review-store name and answers what a from-scratch reading gives;
* a sweep after one plan's file changes, which reports the plans input moved;
* a sweep after a review is stored, which reports the reviews input moved.

The first sweep of the first case is the positive control: it must stat every
plan and list the store, or a counter that saw nothing would pass the later
zero for the wrong reason.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from reckon import _store, file_memo
from reckon.crew import plan_review

PROJECT = "owed-review-footprint-fixture"
PLANS = 6
STAGING_RECORDS = 4
COMMITTED_RECORDS = 3


def _plan_document(slug: str, prose: str = "Deliver the behaviour.") -> str:
    parts = [
        "<html><head>",
        "<title>" + slug + "</title>",
        '<meta name="docs-project" content="' + PROJECT + '">',
        '<meta name="reckon-type" content="plan">',
        '<meta name="plan-slug" content="' + slug + '">',
        '<meta name="plan-status" content="active">',
        '<meta name="plan-version" content="3">',
        "</head><body>",
        '<h2 id="work">Work</h2>',
        "<p>" + prose + "</p>",
        "</body></html>",
    ]
    return "".join(parts)


def _review_record(slug: str, run_id: str) -> str:
    return json.dumps(
        {
            "project": PROJECT,
            "plan_slug": slug,
            "plan_version": 3,
            "rubric": "content",
            "findings": [],
            "review_run_id": run_id,
            "timestamp": "2030-01-01T00:00:00+00:00",
        }
    )


def _forget_change_detection() -> None:
    """Drop the memories that would carry one reading into the next."""
    file_memo.clear()
    for name in ("_PLAN_LISTINGS", "_PLAN_FACTS", "_RECORD_SUMMARIES"):
        held = getattr(plan_review, name, None)
        if isinstance(held, dict):
            held.clear()


def _build_project(root: Path) -> SimpleNamespace:
    home = root / "home"
    docs = root / "repo" / "docs"
    plans_dir = docs / "plans"
    plans_dir.mkdir(parents=True)
    home.mkdir(parents=True, exist_ok=True)
    (home / "mounts.json").write_text(json.dumps({PROJECT: str(docs)}))
    paths = {}
    for number in range(PLANS):
        slug = f"topic-{number:02d}"
        path = plans_dir / (slug + ".html")
        path.write_text(_plan_document(slug))
        paths[slug] = path

    staging = home / "crew" / "reviews" / PROJECT
    staging.mkdir(parents=True)
    for number in range(STAGING_RECORDS):
        name = f"plan-topic-00.v{number}.json"
        (staging / name).write_text(
            _review_record("topic-00", f"review-staging-{number:02d}")
        )

    committed = docs / "state" / PROJECT / "reviews" / "plan"
    for number in range(COMMITTED_RECORDS):
        slug = f"topic-{number:02d}"
        slug_dir = committed / slug
        slug_dir.mkdir(parents=True)
        name = f"{slug}.at-abcdef{number}.json"
        (slug_dir / name).write_text(_review_record(slug, "review-committed-" + slug))

    return SimpleNamespace(
        home=home,
        docs=docs,
        plans_dir=plans_dir,
        staging=staging,
        committed=committed,
        paths=paths,
    )


def _store_roots(project: SimpleNamespace) -> tuple[str, ...]:
    return (
        str(project.home / "crew" / "reviews"),
        str(project.docs / "state" / PROJECT / "reviews"),
    )


def _under(path: object, roots: tuple[str, ...]) -> bool:
    try:
        text = os.path.abspath(os.fspath(path))
    except TypeError:
        return False
    return any(text == root or text.startswith(root + os.sep) for root in roots)


def _instrument(monkeypatch, project: SimpleNamespace, counts: dict) -> None:
    """Count plan-file stats and review-store listings as the gate runs."""
    plans_dir = str(project.plans_dir)
    roots = _store_roots(project)
    real_stat = os.stat
    real_listdir = os.listdir
    real_scandir = os.scandir

    def counting_stat(path, *args, **kwargs):
        try:
            observed = os.fspath(path)
        except TypeError:
            observed = ""
        if observed and os.path.dirname(os.path.abspath(observed)) == plans_dir:
            counts["plan_stat"] += 1
        return real_stat(path, *args, **kwargs)

    def counting_listdir(path="."):
        if _under(path, roots):
            counts["store_listing"] += 1
        return real_listdir(path)

    def counting_scandir(path="."):
        if _under(path, roots):
            counts["store_listing"] += 1
        return real_scandir(path)

    monkeypatch.setattr(os, "stat", counting_stat)
    monkeypatch.setattr(os, "listdir", counting_listdir)
    monkeypatch.setattr(os, "scandir", counting_scandir)


def _footprint() -> dict:
    return plan_review.owed_plan_review_footprint(PROJECT)


@pytest.fixture
def project(tmp_path, monkeypatch):
    """Point every environment-resolved directory at the temporary project."""
    population = _build_project(tmp_path)
    monkeypatch.setenv("RECKON_HOME", str(population.home))
    monkeypatch.setenv("RECKON_RUN_STORE", str(population.home / "runs.db"))
    _store.advance_write_generation(PROJECT)
    _forget_change_detection()
    yield population
    _forget_change_detection()


def test_an_unchanged_sweep_costs_no_plan_stat_and_no_store_listing(
    project, monkeypatch
):
    """Nothing changed: the second sweep pays no per-plan stat and no listing."""
    counts = {"plan_stat": 0, "store_listing": 0}
    _instrument(monkeypatch, project, counts)

    cold = _footprint()
    cold_stats = counts["plan_stat"]
    cold_listings = counts["store_listing"]
    assert cold_stats > 0, f"the first sweep stated {cold_stats} plan files"
    assert cold_listings > 0, (
        f"the first sweep listed the review store {cold_listings} times"
    )

    counts["plan_stat"] = 0
    counts["store_listing"] = 0
    warm = _footprint()
    assert counts["plan_stat"] == 0, (
        f"the unchanged sweep stated {counts['plan_stat']} plan files"
    )
    assert counts["store_listing"] == 0, (
        f"the unchanged sweep listed the review store {counts['store_listing']} times"
    )

    _forget_change_detection()
    fresh = _footprint()
    assert warm["plans"] == fresh["plans"], (cold["plans"], warm["plans"])
    assert warm["reviews"] == fresh["reviews"], (cold["reviews"], warm["reviews"])


def test_a_changed_plan_reports_the_footprint_changed(project):
    """A plan file written through the store moves the plans input."""
    first = _footprint()
    path = project.paths["topic-00"]
    path.write_text(_plan_document("topic-00", "Deliver the changed behaviour."))
    _store.advance_write_generation(PROJECT)

    changed = _footprint()
    assert changed["plans"] != first["plans"], (
        "the sweep after the edit reported an unchanged plans input"
    )

    settled = _footprint()
    assert settled["plans"] == changed["plans"], (
        "the change was not held once it had been read"
    )


def test_a_stored_review_reports_the_footprint_changed(project):
    """A newly stored review moves the reviews input on the next sweep."""
    first = _footprint()
    name = "plan-topic-01.v9.json"
    (project.staging / name).write_text(_review_record("topic-01", "review-1"))

    changed = _footprint()
    assert changed["reviews"] != first["reviews"], (
        "the sweep after the stored review reported an unchanged reviews input"
    )

    settled = _footprint()
    assert settled["reviews"] == changed["reviews"], (
        "the store was relisted after the change had been read"
    )


def test_the_footprint_reuses_the_index_directory_identity(project, monkeypatch):
    """The directory identity is the index's own rule, not a second copy of it."""
    from reckon import metadata_index

    sentinel = [11, 22, 33, 44]
    monkeypatch.setattr(metadata_index, "covered_dir_identity", lambda path: sentinel)
    assert plan_review._directory_identity(project.staging) is sentinel, (
        "the footprint restates the directory identity instead of delegating to "
        "metadata_index.covered_dir_identity"
    )
