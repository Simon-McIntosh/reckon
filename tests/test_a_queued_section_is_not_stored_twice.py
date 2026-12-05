"""Queue matching preserves parallel nodes and updates a repeated node in place."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from reckon.crew import dispatch_batch, runs
from reckon.crew.dispatch import queue_requests
from reckon.crew.node import TaskNode
from tests import test_a_batch_queues_the_chosen_sections as batch_tests


@pytest.fixture()
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return batch_tests.batch_repo.__wrapped__(tmp_path, monkeypatch)


def _node(node_id: str, *, review: bool = False) -> TaskNode:
    return TaskNode(
        id=node_id,
        goal="Review the delivered change" if review else "Build the section",
        plan="" if review else batch_tests.PLAN_A,
        section="" if review else "s1",
        role="review" if review else "implement",
        spec_level="exact",
        done_when="pytest reports the request identity checks passed",
        write_paths=["one.py"],
        time_budget="20m",
    )


def _single(repository: Path, node: TaskNode, session: str) -> str:
    config = deepcopy(batch_tests.CONFIG)
    config["roles"]["review"] = {}
    if node.role == "review":
        brief = repository / "review.txt"
        brief.write_text("Review the delivered change against its tests.")
        node.brief = str(brief)
        node.write_paths = []
    result = queue_requests(
        [node],
        project=batch_tests.PROJECT,
        session=session,
        repo_root=repository,
        config=config,
        allow_unreviewed_plan=True,
    )
    assert len(result) == 1, result
    return next(iter(result))


@pytest.mark.parametrize("session", [batch_tests.SESSION, "another-coordinator"])
def test_a_single_then_batch_dispatch_returns_one_section_request(
    repository: Path, session: str
) -> None:
    first = _single(repository, _node("single-build"), batch_tests.SESSION)
    result = dispatch_batch.queue_batch(
        [
            {
                "project": batch_tests.PROJECT,
                "plan": batch_tests.PLAN_A,
                "section": "s1",
                "node": "batch-build",
                "goal": "Build the section",
                "spec_level": "exact",
                "time_budget": "20m",
                "allow_unreviewed_plan": True,
            }
        ],
        session=session,
        config_for=lambda _project: deepcopy(batch_tests.CONFIG),
        repo_root=repository,
        queue_answers={
            (batch_tests.PROJECT, batch_tests.PLAN_A): {
                "s1": {
                    "section": "s1",
                    "may": True,
                    "reason": dispatch_batch.QUEUE_ANSWER_MAY,
                }
            }
        },
    )

    pointers = runs.list_live(project=batch_tests.PROJECT)
    assert len(pointers) == 1, [(p["run_id"], p["node"]["id"]) for p in pointers]
    assert pointers[0]["node"]["id"] == "single-build"
    assert result["refused"] == 0, json.dumps(result)
    assert result["results"][0]["status"] == "already-queued", result
    assert result["results"][0]["run_id"] == first, result


def test_two_sectionless_reviews_are_both_stored(repository: Path) -> None:
    first = _single(repository, _node("review-one", review=True), batch_tests.SESSION)
    second = _single(repository, _node("review-two", review=True), batch_tests.SESSION)

    assert first != second
    assert {p["run_id"] for p in runs.list_live(project=batch_tests.PROJECT)} == {
        first,
        second,
    }


@pytest.mark.parametrize("phase", ["queued", "awaiting-upstream", "held"])
def test_a_section_lookup_uses_the_same_identity_during_admission(
    repository: Path, phase: str
) -> None:
    first = _single(repository, _node("single-build"), batch_tests.SESSION)
    pointer = runs.read_pointer(first)
    if phase == "admitted":
        runs.write_handover(pointer)
        runs.pointer_path(first).unlink()
    else:
        pointer["phase"] = phase
        runs._write_json(runs.pointer_path(first), pointer)

    existing = runs.existing_node_run(
        batch_tests.PROJECT,
        plan=batch_tests.PLAN_A,
        section="s1",
        node_id="batch-build",
        write_paths=["one.py"],
    )
    assert existing is not None
    assert existing["run_id"] == first


def test_disjoint_write_paths_keep_parallel_nodes(repository: Path) -> None:
    first = _single(repository, _node("build-one"), batch_tests.SESSION)
    other = _node("build-two")
    other.write_paths = ["two.py"]
    second = _single(repository, other, batch_tests.SESSION)

    assert first != second
    pointers = runs.list_live(project=batch_tests.PROJECT)
    assert {p["node"]["id"] for p in pointers} == {"build-one", "build-two"}
    assert {tuple(p["node"]["write_paths"]) for p in pointers} == {
        ("one.py",),
        ("two.py",),
    }


def test_same_node_updates_its_write_paths(repository: Path) -> None:
    first = _single(repository, _node("build-one"), batch_tests.SESSION)
    changed = _node("build-one")
    changed.write_paths = ["two.py"]
    second = _single(repository, changed, batch_tests.SESSION)

    assert second == first
    pointers = runs.list_live(project=batch_tests.PROJECT)
    assert len(pointers) == 1
    assert pointers[0]["node"]["write_paths"] == ["two.py"]


def test_same_node_match_precedes_another_nodes_matching_scope(
    repository: Path,
) -> None:
    first = _single(repository, _node("build-one"), batch_tests.SESSION)
    other = _node("build-two")
    other.write_paths = ["two.py"]
    second = _single(repository, other, batch_tests.SESSION)
    changed = _node("build-two")
    changed.write_paths = ["one.py"]

    assert _single(repository, changed, batch_tests.SESSION) == second
    assert runs.read_pointer(first)["node"]["id"] == "build-one"
    assert runs.read_pointer(second)["node"]["write_paths"] == ["one.py"]


@pytest.mark.parametrize("phase", ["working", "admitted"])
def test_another_node_does_not_match_a_launched_request(
    repository: Path, phase: str
) -> None:
    first = _single(repository, _node("build-one"), batch_tests.SESSION)
    pointer = runs.read_pointer(first)
    if phase == "admitted":
        runs.write_handover(pointer)
        runs.pointer_path(first).unlink()
    else:
        pointer["phase"] = phase
        runs._write_json(runs.pointer_path(first), pointer)

    assert (
        runs.existing_node_run(
            batch_tests.PROJECT,
            plan=batch_tests.PLAN_A,
            section="s1",
            node_id="build-two",
            write_paths=["one.py"],
        )
        is None
    )
    assert (
        runs.existing_node_run(
            batch_tests.PROJECT,
            plan=batch_tests.PLAN_A,
            section="s1",
            node_id="build-one",
            write_paths=["changed.py"],
        )["run_id"]
        == first
    )
