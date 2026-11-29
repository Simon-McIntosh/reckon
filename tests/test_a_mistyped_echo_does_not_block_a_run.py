"""Orientation echoes are repaired only after git proves the run's scope."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path

import pytest

from reckon.crew.dispatch_sessions import _apply_orientation_check
from reckon.crew.recovery_classification import classify_pointer
from reckon.crew.runs import run_dir


def _git(tree: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(tree), *args],
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()


def _commit(tree: Path, path: str) -> str:
    (tree / path).parent.mkdir(parents=True, exist_ok=True)
    (tree / path).write_text("delivered\n")
    _git(tree, "add", path)
    _git(tree, "commit", "-m", "fix: deliver content\n\nRecord the scoped content.")
    return _git(tree, "rev-parse", "HEAD")


@pytest.fixture
def delivered(tmp_path: Path) -> tuple[dict, Path]:
    tree = tmp_path / "repository"
    tree.mkdir()
    _git(tree, "init", "-q")
    _git(tree, "config", "user.email", "test@example.invalid")
    _git(tree, "config", "user.name", "Test")
    base = _commit(tree, "seed.txt")
    head = _commit(tree, "allowed.txt")
    manifest = run_dir("delivered-run") / "manifest.md"
    manifest.parent.mkdir(parents=True)
    record = {
        "run_id": "delivered-run",
        "project": "fixture",
        "launch": "in-harness",
        "task": "completed-task",
        "phase": "complete",
        "measure_only": True,
        "process_alive": False,
        "repo": str(tree),
        "worktree": str(tree),
        "base_sha": base,
        "node": {
            "id": "scoped-delivery",
            "role": "implement",
            "write_paths": ["allowed.txt", "another.txt"],
        },
        "manifest_path": str(manifest),
        "manifest_baseline_mtime_ns": 0,
    }
    _report(record, manifest, commits=[head])
    return record, manifest


def _report(record: dict, manifest: Path, **overrides: object) -> None:
    fields = {
        "orientation_worktree": record["worktree"],
        "orientation_base_sha": record["base_sha"],
        "orientation_write_paths": record["node"]["write_paths"],
        "status": "complete",
        **overrides,
    }
    manifest.write_text(
        "".join(
            f"{key}: {json.dumps(value) if isinstance(value, list) else value}\n"
            for key, value in fields.items()
        )
    )


@pytest.mark.parametrize("field", ["base_sha", "write_paths", "worktree"])
def test_an_echo_difference_is_repaired_from_the_run(delivered, field):
    record, manifest = delivered
    values = {
        "base_sha": record["base_sha"][:-1] + "z",
        "write_paths": ["allowed.txt"],
        "worktree": str(manifest.parent / "mistyped-tree"),
    }
    _report(record, manifest, **{f"orientation_{field}": values[field]})
    original = copy.deepcopy(record)
    _apply_orientation_check(record, manifest)
    assert record["phase"] == "complete", record
    assert record["orientation_check"]["matched"] is True
    repair = record["orientation_check"]["repaired_echo"][field]
    assert repair["reported"] == values[field]
    expected = (
        original["node"]["write_paths"] if field == "write_paths" else original[field]
    )
    assert repair["expected"] == expected
    before_classification = copy.deepcopy(original)
    classified = classify_pointer(original)
    assert classified["classification"] == "promotable", classified
    assert classified["orientation_check"]["repaired_echo"][field] == repair
    assert original == before_classification, (
        "classification must not mutate the pointer"
    )


def test_a_mergeable_commit_beside_the_declared_path_no_longer_blocks(delivered):
    """A source file beside the declared one is reconciled by the merge."""
    record, manifest = delivered
    head = _commit(Path(record["worktree"]), "outside.txt")
    _report(record, manifest, commits=[head], orientation_write_paths=["allowed.txt"])
    _apply_orientation_check(record, manifest)

    assert record["orientation_check"]["matched"] is True, record["orientation_check"]
    assert record.get("phase") != "blocked", record


def test_an_undeclared_exclusive_commit_stays_blocked_and_names_its_kind(delivered):
    """A class a merge cannot reconcile still needs the dispatch to name it."""
    record, manifest = delivered
    head = _commit(Path(record["worktree"]), "docs/plans/another-plan.html")
    _report(record, manifest, commits=[head], orientation_write_paths=["allowed.txt"])
    original = copy.deepcopy(record)
    _apply_orientation_check(record, manifest)

    assert record["phase"] == "blocked", record
    assert "docs/plans/another-plan.html" in record["detail"]
    assert "a plan document" in record["detail"]
    classified = classify_pointer(original)
    assert classified["classification"] == "blocked", classified
    assert "docs/plans/another-plan.html" in classified["detail"]


def test_a_nonancestor_pointer_base_stays_blocked(delivered):
    record, manifest = delivered
    tree = Path(record["worktree"])
    unrelated = _git(tree, "commit-tree", "HEAD^{tree}", "-m", "unrelated root")
    record["base_sha"] = unrelated
    _report(record, manifest)
    original = copy.deepcopy(record)
    _apply_orientation_check(record, manifest)
    assert record["phase"] == "blocked", record
    assert "ancestor" in record["detail"]
    assert classify_pointer(original)["classification"] == "blocked"


@pytest.mark.parametrize("described", [False, True])
def test_a_commit_from_another_worktree_stays_blocked(delivered, tmp_path, described):
    record, manifest = delivered
    tree = Path(record["worktree"])
    foreign = tmp_path / "foreign-tree"
    _git(tree, "worktree", "add", "--detach", str(foreign), record["base_sha"])
    try:
        head = _commit(foreign, "allowed.txt")
        # Make the foreign object distinct from the run's own commit.
        _git(foreign, "commit", "--allow-empty", "-m", "foreign work")
        head = _git(foreign, "rev-parse", "HEAD")
        citation = f"{head} foreign work" if described else head
        _report(record, manifest, commits=[citation], orientation_worktree=str(foreign))
        original = copy.deepcopy(record)
        _apply_orientation_check(record, manifest)
        assert record["phase"] == "blocked", record
        assert "worktree" in record["detail"]
        assert head in record["detail"]
        assert classify_pointer(original)["classification"] == "blocked"
    finally:
        _git(tree, "worktree", "remove", str(foreign))


def test_a_stored_echo_refusal_is_rechecked(delivered):
    record, manifest = delivered
    record.update(
        phase="blocked",
        detail="orientation mismatch: base_sha",
        orientation_check={"matched": False, "mismatches": ["base_sha"]},
    )
    _report(record, manifest, orientation_base_sha="mistyped")
    _apply_orientation_check(record, manifest)
    assert record["phase"] == "complete", record
    assert "base_sha" in record["orientation_check"]["repaired_echo"]


def test_a_matching_echo_does_not_hide_a_later_scope_escape(delivered):
    record, manifest = delivered
    _apply_orientation_check(record, manifest)
    assert record["orientation_check"]["matched"] is True
    _commit(Path(record["worktree"]), "docs/plans/later-plan.html")
    _apply_orientation_check(record, manifest)
    assert record["phase"] == "blocked", record
    assert "docs/plans/later-plan.html" in record["detail"]


def test_an_outside_path_added_then_deleted_still_counts(delivered):
    record, manifest = delivered
    tree = Path(record["worktree"])
    _commit(tree, "docs/plans/temporary.html")
    _git(tree, "rm", "docs/plans/temporary.html")
    _git(tree, "commit", "-m", "fix: remove temporary content\n\nRemove the content.")
    _apply_orientation_check(record, manifest)
    assert record["phase"] == "blocked", record
    assert "docs/plans/temporary.html" in record["detail"]


def test_an_empty_echo_of_the_scope_is_repaired(delivered):
    record, manifest = delivered
    _report(record, manifest, orientation_write_paths=[])
    _apply_orientation_check(record, manifest)
    assert record["phase"] == "complete", record
    assert record["orientation_check"]["repaired_echo"]["write_paths"]["reported"] == []


def test_an_absent_orientation_echo_does_not_assert_a_mismatch(delivered):
    record, manifest = delivered
    manifest.write_text("status: complete\n")
    _apply_orientation_check(record, manifest)
    assert "orientation_check" not in record
    assert classify_pointer(record)["classification"] == "promotable"


def test_an_unchanged_classification_reuses_the_git_reading(delivered, monkeypatch):
    from reckon.crew import dispatch_sessions

    record, _ = delivered
    assert classify_pointer(record)["classification"] == "promotable"

    def unexpected_read(*args, **kwargs):
        pytest.fail("an unchanged run repeated its git measurement")

    monkeypatch.setattr(dispatch_sessions, "_worktree_git_read", unexpected_read)
    assert classify_pointer(record)["classification"] == "promotable"


def test_a_classification_rechecks_scope_after_the_head_moves(delivered):
    record, _ = delivered
    assert classify_pointer(record)["classification"] == "promotable"
    _commit(Path(record["worktree"]), "docs/plans/moved-plan.html")
    classified = classify_pointer(record)
    assert classified["classification"] == "blocked", classified
    assert "docs/plans/moved-plan.html" in classified["detail"]


@pytest.mark.parametrize("form", ["absence", "comma-separated-absence", "described"])
def test_free_text_commit_fields_do_not_imply_foreign_work(delivered, form):
    record, manifest = delivered
    head = _git(Path(record["worktree"]), "rev-parse", "HEAD")
    commits = {
        "absence": "none (read-only review; findings written to the record)",
        "comma-separated-absence": "none, read-only report with no repository work",
        "described": f"{head} fix: deliver content",
    }[form]
    _report(record, manifest, commits=commits, orientation_base_sha="mistyped")
    original = copy.deepcopy(record)
    _apply_orientation_check(record, manifest)
    assert record["phase"] == "complete", record
    assert record["orientation_check"]["matched"] is True
    assert "base_sha" in record["orientation_check"]["repaired_echo"]
    assert classify_pointer(original)["classification"] == "promotable"
