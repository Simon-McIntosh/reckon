"""A gate replay runs in the checkout, not in the tree the worker's log names.

A worker that measured its gate in a scratch tree records the command as it ran
there, ``cd <tree> && ...``, and its log's ``# tree:`` header names that tree.
By the time the gate is replayed the tree is gone. The replay rewrites it to
the checkout being replayed, as it does the worker's worktree, so the command
measures the tree that ships instead of failing on a missing directory.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from reckon import flight
from reckon.crew import promotion_gate


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def project(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "subject.py").write_text("VALUE = 'base'\n")
    _git(repo, "add", "subject.py")
    _git(repo, "commit", "-qm", "test: prepare base\n\nRecord fixture inputs.")
    monkeypatch.setattr(
        flight,
        "resolve",
        lambda *args, **options: SimpleNamespace(config={"landing": {}}),
    )
    return repo


def _gate(tmp_path: Path, *, header: bool) -> dict:
    gone = tmp_path / "scratch" / "rev-tree"
    log = tmp_path / "gate.log"
    lines = ["# revision: 0123456789abcdef"]
    if header:
        lines.append(f"# tree: {gone}")
    command = f"cd {gone} && test -f subject.py"
    lines += [f"# command: {command}", "1 passed", "EXIT=0", ""]
    log.write_text("\n".join(lines))
    return {"command": command, "log_path": str(log)}


def _replay(repo: Path, gate_check: dict) -> dict:
    return promotion_gate.rerun_gate_at_integrated_revision(
        repository=repo,
        gate_check=gate_check,
        base_verdict="passed",
        integrated_revision="HEAD",
        timeout_seconds=60.0,
        replay_log_path=repo.parent / "verify-gate.log",
    )


def test_the_tree_a_gate_log_names_is_rewritten_to_the_checkout(project, tmp_path):
    gate = _gate(tmp_path, header=True)
    report = _replay(project, gate)

    gone = str(tmp_path / "scratch" / "rev-tree")
    assert report["integrated_verdict"] == "passed", report
    assert gone in report["worktree_roots_rewritten"]
    assert gone not in report.get("replayed_command", "")


def test_without_the_header_the_dead_tree_is_still_entered(project, tmp_path):
    # Negative control: the same command with no ``# tree:`` header changes
    # into the missing directory, so the rewrite above is what carries it.
    gate = _gate(tmp_path, header=False)
    report = _replay(project, gate)

    assert report["integrated_verdict"] != "passed", report
    assert report["worktree_roots_rewritten"] == []


def test_only_the_leading_header_block_names_a_tree(tmp_path):
    log = tmp_path / "gate.log"
    log.write_text(
        "# revision: abc\n# tree: /scratch/real-tree\n# command: x\n"
        "output line\n# tree: /scratch/from-test-output\n"
    )
    assert promotion_gate.recorded_gate_trees({"log_path": str(log)}) == (
        "/scratch/real-tree",
    )
    assert promotion_gate.recorded_gate_trees({"log_path": str(tmp_path / "no")}) == ()
    assert promotion_gate.recorded_gate_trees(None) == ()
