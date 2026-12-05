"""Waiting rows identify their stored text and each launch field's authority."""

from __future__ import annotations

import importlib
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from reckon import flight
from reckon.crew import dispatch_batch, dispatch_plan, queue_edit, queue_view, runs
from reckon.crew.node import TaskNode
from tests.test_a_batch_queues_the_chosen_sections import CONFIG, PROJECT, SESSION
from tests.test_a_batch_queues_the_chosen_sections import batch_repo as _batch_repo


@pytest.fixture()
def repository(tmp_path, monkeypatch):
    repo = _batch_repo.__wrapped__(tmp_path, monkeypatch)
    monkeypatch.setattr(
        flight, "resolve", lambda *a, **k: SimpleNamespace(config=CONFIG)
    )
    return repo


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _queue(repo: Path, **fields) -> dict:
    entry = {
        "project": PROJECT,
        "plan": "plan-a",
        "section": "s1",
        "node": "build-component",
        "goal": "Build the component",
        "time_budget": "20m",
        "spec_level": "exact",
        **fields,
    }
    result = dispatch_batch.queue_batch(
        [entry], session=SESSION, config_for=lambda _: CONFIG, repo_root=repo
    )
    assert result["queued"] == 1, result
    return runs.read_pointer(result["results"][0]["run_id"])


def _row(pointer: dict) -> dict:
    return queue_view._row(pointer, moment=datetime.now(UTC), placement={}, waits=[])


def _change(repo: Path, before="one check passes", after="one revised check passes"):
    path = repo / "docs/plans/plan-a.html"
    text = path.read_text()
    assert before in text
    path.write_text(text.replace(before, after))
    _git(repo, "add", "docs/plans/plan-a.html")
    _git(repo, "commit", "-qm", "docs: revise component contract")


def test_a_changed_section_names_its_stored_revision_and_launch_text(repository):
    revision = _git(repository, "rev-parse", "HEAD")
    pointer = _queue(repository)
    _change(repository)
    row = _row(runs.read_pointer(pointer["run_id"]))
    assert row["plan_revision"] == revision
    assert row["section_changed"] is True
    assert row["launch_fields"]["done_when"] == "current-section"
    assert row["launch_fields"]["write_paths"] == "current-section"
    assert row["launch_source"] == "mixed"
    # The read reports authority without rewriting the queued request.
    assert (
        runs.read_pointer(pointer["run_id"])["node"]["done_when"]
        == pointer["node"]["done_when"]
    )


def test_an_unchanged_section_stays_unchanged_when_another_section_moves(repository):
    pointer = _queue(repository)
    _change(repository, "two check passes", "two revised check passes")
    row = _row(pointer)
    assert row["section_changed"] is False
    assert row["launch_fields"]["done_when"] == "current-section"


def test_a_queue_edited_done_when_uses_its_stored_field(repository):
    pointer = _queue(repository)
    queue_edit.edit(
        pointer["run_id"],
        done_when="pytest tests/test_component.py passes",
        project=PROJECT,
    )
    _change(repository)
    row = _row(runs.read_pointer(pointer["run_id"]))
    assert row["section_changed"] is True
    assert row["launch_fields"]["done_when"] == "stored-fields"
    assert row["launch_fields"]["write_paths"] == "current-section"


def test_a_supplied_done_when_equal_to_the_section_is_still_stored(repository):
    read = dispatch_batch._PlanRead(PROJECT, "plan-a", repository)
    pointer = _queue(repository, done_when=read.done_when("s1"))
    _change(repository)
    assert _row(pointer)["launch_fields"]["done_when"] == "stored-fields"


def test_a_review_without_a_section_marks_section_fields_not_applicable(repository):
    dispatch = importlib.import_module("reckon.crew.dispatch")
    revision = _git(repository, "rev-parse", "HEAD")
    node = TaskNode(
        id="review-component", goal="Review the component", plan="", role="review"
    )
    record = dispatch._queued_request_record(
        run_id="r-review-component",
        project=PROJECT,
        node=node,
        repo_root=repository,
        session=SESSION,
        backend_name="clive",
        launch_kind="cli",
        lane_allowance={},
        dispatch_options={},
        queued_at=datetime.now(UTC).isoformat(),
    )
    row = _row(record)
    assert row["plan_revision"] == revision
    assert row["section_changed"] is None
    assert row["launch_source"] == "not-applicable"
    assert row["launch_fields"] == {}


def test_an_unreadable_plan_does_not_report_an_unchanged_section(repository):
    pointer = _queue(repository)
    (repository / "docs/plans/plan-a.html").unlink()
    row = _row(pointer)
    assert row["section_changed"] is None
    assert row["launch_source"] == "unavailable"
    assert row["section_error"]


def test_a_legacy_request_does_not_invent_a_stored_revision(repository):
    pointer = _queue(repository)
    pointer.pop("plan_revision", None)
    pointer.pop("review_contract", None)
    row = _row(pointer)
    assert row["plan_revision"] is None
    assert row["section_changed"] is None


def test_single_section_defaults_keep_their_marks_until_the_request_is_stored(
    repository,
):
    dispatch = importlib.import_module("reckon.crew.dispatch")
    node = TaskNode(
        id="single-component", goal="Build the component", plan="plan-a", section="s1"
    )
    dispatch_plan.plan_dispatch(
        node=node,
        config=CONFIG,
        project=PROJECT,
        repo=repository,
        route="deterministic",
        allow_unreviewed_plan=True,
    )
    record = dispatch._queued_request_record(
        run_id="r-single-component",
        project=PROJECT,
        node=node,
        repo_root=repository,
        session=SESSION,
        backend_name="clive",
        launch_kind="cli",
        lane_allowance={},
        dispatch_options={},
        queued_at=datetime.now(UTC).isoformat(),
    )
    assert "done_when" in record["node"]["section_derived"]
    assert "write_paths" in record["node"]["section_derived"]


def test_direct_queue_defaults_keep_their_marks(repository):
    dispatch = importlib.import_module("reckon.crew.dispatch")
    node = TaskNode(
        id="queued-component",
        goal="Build the component",
        plan="plan-a",
        section="s1",
        time_budget="20m",
        spec_level="exact",
    )
    stored = dispatch.queue_requests(
        [node], project=PROJECT, session=SESSION, repo_root=repository, config=CONFIG
    )
    pointer = runs.read_pointer(next(iter(stored)))
    assert "done_when" in pointer["node"]["section_derived"]
    _change(repository)
    assert _row(pointer)["launch_fields"]["done_when"] == "current-section"


def test_a_whole_plan_request_keeps_its_section_marks(repository):
    result = dispatch_batch.queue_plan(
        PROJECT,
        "plan-a",
        session=SESSION,
        config_for=lambda _: CONFIG,
        repo_root=repository,
    )
    assert result["queued"] == 3, result
    pointer = runs.read_pointer(result["results"][0]["run_id"])
    assert "done_when" in pointer["node"]["section_derived"]
    assert _row(pointer)["launch_fields"]["done_when"] == "current-section"
