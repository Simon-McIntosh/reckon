"""A figure review stays owed after the text review moves a run to promotable.

The lander refuses a run whose changed figures carry no figure review at its
head. A stored text review classifies the run promotable, so a figure review
composed only for scoring runs is never composed again once a congested lane
held its first attempt, and the run can never land.
"""

from __future__ import annotations

import importlib
from typing import Any

import pytest

from reckon.crew import recovery_review_dispatch as recovery
from reckon.crew import recovery_watch
from tests.test_figure_review import FIGURE, RUN_ID, project  # noqa: F401


def _classified(classification: str):
    def classify(record: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "run_id": str(record.get("run_id") or ""),
            "classification": classification,
            "detail": "",
        }

    return classify


def _capture_composition(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    composed: list[dict] = []

    def compose(record, fields, **_kwargs):
        composed.append(dict(fields))
        return {"run_id": record["run_id"], "dispatched": True, "review_run_id": "fig"}

    monkeypatch.setattr(recovery, "_dispatch_composed_review", compose)
    return composed


@pytest.mark.parametrize("classification", ["scoring", "promotable"])
def test_a_figure_review_is_composed_for_a_delivered_run(
    project: dict,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    classification: str,
) -> None:
    monkeypatch.setattr(recovery, "classify_pointer", _classified(classification))
    composed = _capture_composition(monkeypatch)

    report = recovery._dispatch_figure_review_for_run(
        project["record"],
        [FIGURE],
        config=project["config"],
        launcher=None,
        allow_unreconciled_runs=False,
        prefer_local=True,
        dry_run=False,
    )

    assert report["dispatched"] is True, report
    assert len(composed) == 1


def test_a_running_run_gets_no_figure_review(
    project: dict,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(recovery, "classify_pointer", _classified("running"))
    composed = _capture_composition(monkeypatch)

    report = recovery._dispatch_figure_review_for_run(
        project["record"],
        [FIGURE],
        config=project["config"],
        launcher=None,
        allow_unreconciled_runs=False,
        prefer_local=True,
        dry_run=False,
    )

    assert report["dispatched"] is False
    assert "running" in report["reason"]
    assert composed == []


@pytest.mark.parametrize(
    ("attempt", "owed"),
    [
        (None, False),
        ({"status": "lane-paused", "run_id": None}, True),
        ({"status": "awaiting-lane", "run_id": None}, True),
        ({"status": "refused", "run_id": None}, False),
        ({"status": "dispatched", "run_id": "r-fig"}, False),
        ({"status": "lane-paused", "run_id": "r-fig"}, False),
    ],
)
def test_only_an_unlaunched_unrefused_figure_attempt_is_retried(
    attempt: dict | None, owed: bool
) -> None:
    record: dict[str, Any] = {"run_id": RUN_ID}
    if attempt is not None:
        record[recovery.FIGURE_REVIEW_DISPATCH_FIELD] = attempt

    assert recovery.figure_review_retry_owed(record) is owed


def test_the_sweep_retries_a_held_figure_review_on_a_promotable_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = {
        "run_id": "held-figure",
        "project": "sample",
        "session": "s",
        recovery.FIGURE_REVIEW_DISPATCH_FIELD: {
            "status": "lane-paused",
            "run_id": None,
        },
    }
    plain = {"run_id": "plain-promotable", "project": "sample", "session": "s"}
    swept: list[str] = []
    monkeypatch.setattr(recovery_watch, "list_live", lambda: [held, plain])
    # The package re-exports a function named dispatch, so the module is
    # reached through the import system rather than as a package attribute.
    dispatch_module = importlib.import_module("reckon.crew.dispatch")
    monkeypatch.setattr(
        dispatch_module,
        "observe",
        lambda run_id, config=None: {"held-figure": held, "plain-promotable": plain}[
            run_id
        ],
    )
    monkeypatch.setattr(
        recovery_watch, "_derive_missing_manifest", lambda record, config=None: record
    )
    monkeypatch.setattr(recovery_watch, "classify_pointer", _classified("promotable"))
    monkeypatch.setattr(
        recovery_watch,
        "dispatch_review_for_run",
        lambda record, **_kwargs: (
            swept.append(record["run_id"])
            or {"run_id": record["run_id"], "dispatched": True, "review_run_id": "fig"}
        ),
    )

    recovery_watch.recover(
        project="sample", config={}, dispatch_reviews=True, any_session=True
    )

    assert swept == ["held-figure"]
