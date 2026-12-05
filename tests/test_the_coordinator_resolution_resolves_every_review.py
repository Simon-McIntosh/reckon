"""Resolving a plan's coordinator costs one pass over the rows, whatever reviews it holds.

A run review names its subject in its node id, and the resolver turns that
source into the reviewed run's id with the rule ``dispatch_sessions`` owns. The
rule applied once over a row set is linear; applied once per review over the
same set it is quadratic in the rows, and a project's ledger holds thousands of
them. A row the dispatch window discards cannot change any plan's answer, so the
window is checked before a row's plan is resolved at all.

The fixture is hermetic: ``RECKON_HOME`` is a temp tree, the checkout holding
the plans and the temp ledger is a temp directory, and every dispatch instant is
fixed arithmetic against a pinned ``now``. The cost is counted through the
readers the code uses — the node-id reader inside the subject rule, and the
resolver's own plan lookup — and bounded by the fixture's own row count, so no
case rests on a literal.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from reckon import ledger
from reckon.crew import dispatch_sessions, plan_coordinator

PROJECT = "reckon"

NOW = datetime(2026, 11, 6, 12, 0, 0, tzinfo=UTC)
WINDOW = "168h"
STAMP = "%Y-%m-%dT%H:%M:%SZ"

OUTSIDE_ROWS = 1700
INSIDE_ROWS = 300
POINTER_ROWS = 100
PLAN_COUNT = 4
REVIEW_EVERY = 3


def _document(
    run_id: str,
    plan: str,
    node: str,
    session: str,
    dispatched_at: str,
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "project": PROJECT,
        "plan": plan,
        "node": node,
        "session": session,
        "dispatched_at": dispatched_at,
        "completed_at": dispatched_at,
        "phase": "complete",
    }


def _write_plan(docs: Path, slug: str) -> None:
    plans = docs / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    (plans / f"{slug}.html").write_text(
        "<!doctype html>\n<html><head>"
        f'<meta name="docs-project" content="{PROJECT}">\n'
        f'<meta name="plan-owner" content="Owner of {slug}">\n'
        "</head><body><h1>" + slug + "</h1></body></html>\n",
        encoding="utf-8",
    )


def _build_rows(root: Path) -> list[dict[str, Any]]:
    docs = root / "docs"
    for index in range(PLAN_COUNT):
        _write_plan(docs, f"plan-{index}")
    outside_at = (NOW - timedelta(days=30)).strftime(STAMP)
    inside_at = (NOW - timedelta(days=1)).strftime(STAMP)
    rows: list[dict[str, Any]] = [
        _document(
            f"r-outside-{index:05d}",
            f"plan-{index % PLAN_COUNT}",
            f"node-outside-{index:05d}",
            f"session-outside-{index % 30}",
            outside_at,
        )
        for index in range(OUTSIDE_ROWS)
    ]
    rows.extend(
        _document(
            f"r-inside-{index:05d}",
            f"plan-{index % PLAN_COUNT}",
            f"node-inside-{index:05d}",
            f"session-inside-{index % 30}",
            inside_at,
        )
        for index in range(INSIDE_ROWS)
    )
    for index in range(1, len(rows), REVIEW_EVERY):
        row = rows[index]
        row["plan"] = ""
        row["node"] = "review-of-" + str(rows[index - 1]["node"])
    for row in rows:
        path = ledger.run_path(PROJECT, row["run_id"], root=root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(ledger.serialize_run(row), encoding="utf-8")
    return rows


def _build_pointers(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    inside_at = (NOW - timedelta(hours=6)).strftime(STAMP)
    subjects = [row for row in rows if str(row["plan"]).startswith("plan-")]
    pointers: list[dict[str, Any]] = []
    for index in range(POINTER_ROWS):
        subject = subjects[index % len(subjects)]
        node_id = (
            "review-of-" + str(subject["node"])
            if index % 2 == 0
            else f"node-live-{index:04d}"
        )
        pointers.append(
            {
                "run_id": f"r-live-{index:04d}",
                "project": PROJECT,
                "session": f"session-live-{index % 5}",
                "node": {"id": node_id, "plan": f"plan-{index % PLAN_COUNT}"},
                "dispatched_at": inside_at,
                "created_at": inside_at,
                "phase": "running",
            }
        )
    return pointers


@pytest.fixture(scope="module")
def fixture_project(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    root = tmp_path_factory.mktemp("coordinator-reviews") / "repo"
    root.mkdir()
    rows = _build_rows(root)
    return {"root": root, "rows": rows, "pointers": _build_pointers(rows)}


def _resolve(fixture: Mapping[str, Any]) -> dict[str, Any]:
    return plan_coordinator.resolve_plan_coordinators(
        PROJECT,
        root=fixture["root"],
        now=NOW,
        window=WINDOW,
        pointers=fixture["pointers"],
    )


def _count_node_id_reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count the node-id reads the subject rule makes, through the reader it uses."""
    reads = [0]
    real = dispatch_sessions._record_node_id

    def recording(*args: Any, **kwargs: Any) -> str:
        reads[0] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(dispatch_sessions, "_record_node_id", recording)
    return reads


def _count_plan_lookups(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count the rows whose plan the resolver resolved."""
    lookups = [0]
    real = plan_coordinator._plan_of_run

    def recording(*args: Any, **kwargs: Any):
        lookups[0] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(plan_coordinator, "_plan_of_run", recording)
    return lookups


def test_the_subject_rule_reads_the_rows_once(
    fixture_project: Mapping[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One pass over the rows, not one pass per review.

    The bound is a multiple of the fixture's own row count, so it measures the
    resolver against this fixture however the fixture is sized: a resolver
    scanning the rows once per review exceeds it by the number of reviews,
    which this fixture holds in hundreds.
    """
    reads = _count_node_id_reads(monkeypatch)
    _resolve(fixture_project)
    population = len(fixture_project["rows"]) + len(fixture_project["pointers"])
    assert reads[0] > 0
    assert reads[0] <= 3 * population


def test_the_window_is_checked_before_a_rows_plan_is_resolved(
    fixture_project: Mapping[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row the window discards is never resolved to a plan.

    Only the rows dispatched inside the window can decide a plan's answer, so
    the resolver resolves a plan for those and for nothing else. The bound is
    the fixture's own in-window population, not a literal: the fixture's
    out-of-window rows outnumber them several times over.
    """
    lookups = _count_plan_lookups(monkeypatch)
    _resolve(fixture_project)
    inside_at = (NOW - timedelta(days=1)).strftime(STAMP)
    records = list(fixture_project["rows"]) + list(fixture_project["pointers"])
    inside = sum(1 for record in records if str(record["dispatched_at"]) >= inside_at)
    # A review costs one further lookup, for the run it reviews, so the bound is
    # every in-window row plus each of those reviews' subjects.
    reviews = sum(
        1
        for record in records
        if str(record["dispatched_at"]) >= inside_at
        and dispatch_sessions._record_node_id(record).startswith("review-of-")
    )
    assert lookups[0] > 0
    assert lookups[0] <= inside + reviews


def test_a_review_row_resolves_to_its_subjects_plan(
    fixture_project: Mapping[str, Any],
) -> None:
    """The review rows feed the answer, so the fixture reaches the rule.

    A review names no plan of its own; the plan it lands on is its subject's.
    At least one plan's winning row is therefore matched through its node id,
    which is the resolution this fixture exists to make the resolver perform.
    """
    answer = _resolve(fixture_project)
    plans = answer["plans"]
    assert len(plans) == PLAN_COUNT
    assert all(row["tier"] == "coordinator" for row in plans.values())
    assert any(row["matched_by"] == "node" for row in plans.values())


class _PerSourceScan:
    """The base spelling of the subject rule: resolve each source by scanning.

    It is the rule the resolver applied before this fixture became one call: a
    run-id source answers as itself, a node-id source answers as the latest
    record carrying that node, and an unknown source answers as itself.
    """

    def __init__(self, records: Any) -> None:
        self._records = list(records)

    def get(self, source: str, default: str | None = None) -> str | None:
        if not source:
            return default
        records = self._records
        if any(str(item.get("run_id") or "") == source for item in records):
            return source
        named = [
            item
            for item in records
            if dispatch_sessions._record_node_id(item) == source
        ]
        if not named:
            return source
        named.sort(
            key=lambda item: str(
                item.get("completed_at") or item.get("created_at") or ""
            )
        )
        return str(named[-1].get("run_id") or source)


def test_the_resolution_equals_the_per_source_rule(
    fixture_project: Mapping[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The single pass answers exactly what resolving each source answered.

    The comparison arm is the per-source rule itself, applied through the same
    lookup, so the two answers are compared on this fixture rather than on a
    written-down expectation.
    """
    head = _resolve(fixture_project)["plans"]
    monkeypatch.setattr(
        plan_coordinator,
        "_reviewed_run_index",
        _PerSourceScan,
        raising=False,
    )
    base = _resolve(fixture_project)["plans"]
    assert head == base
