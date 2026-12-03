"""A run parked on an external wait is held by promotion's own two readers.

A run that parks between turns keeps its live pointer while its phase reads
terminal-looking and its worker process is gone. The wide claim
(``_live_pointer_worktrees``) keeps every worktree a live pointer names,
whatever its phase; the phase-gated ``_live_worktree_claims`` reads a parked
pointer as finished. Promotion's repository tree boundary check and its worktree
audit both decided liveness through the phase-gated read, so a parked run's tree
counted as reclaimable in the audit and an edit it was still making was charged
to whichever run promoted next.

These tests park a run on an external wait — a dead pid, a terminal-looking
phase and a manifest naming the job it waits on — and show both readers count
its tree as held. Everything is synthesised under a temporary configuration
home; no real fleet directory is read or written.
"""

from __future__ import annotations

import ast
import importlib
import json
import subprocess
from pathlib import Path

import pytest

from reckon.crew.routing import _repository_tree_snapshot
from reckon.crew.runs import _write_json, pointer_path, run_dir
from tests.helpers.git import git as _git

promotion_records = importlib.import_module("reckon.crew.promotion_records")
promotion_scope = importlib.import_module("reckon.crew.promotion_scope")

PROJECT = "parked-run-fixture"
DECLARED = "watched.txt"


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A private configuration home, so no live run or ledger is ever read."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    return config_home


def _dead_pid() -> int:
    """A pid the kernel reports as gone: a reaped child."""
    process = subprocess.Popen(["true"])
    process.wait()
    return process.pid


def _repository(base: Path) -> Path:
    root = base / "repo"
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    (root / "docs" / "state" / PROJECT / "shared-write-paths.json").write_text(
        json.dumps({"shared_roots": []}), encoding="utf-8"
    )
    (root / DECLARED).write_text("seed\n", encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
        ("add", DECLARED, f"docs/state/{PROJECT}/shared-write-paths.json"),
        ("commit", "-q", "-m", "chore: seed"),
    ):
        _git(root, *arguments)
    return root


def _worktree(repository: Path, base: Path, name: str) -> Path:
    tree = base / "trees" / name
    tree.parent.mkdir(exist_ok=True)
    _git(repository, "worktree", "add", "-q", "--detach", str(tree), "HEAD")
    return tree


def _park(repository: Path, run_id: str, tree: Path) -> None:
    """A live pointer for a run parked mid-measure, and its waiting manifest."""
    _write_json(
        Path(pointer_path(run_id)),
        {
            "run_id": run_id,
            "pid": _dead_pid(),
            "phase": "complete",
            "worktree": str(tree),
            "repo": str(repository),
            "project": PROJECT,
            "node": {
                "id": "parked-node",
                "write_paths": [DECLARED],
            },
        },
    )
    directory = run_dir(run_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "manifest.md").write_text(
        "node: parked-node\n"
        "status: waiting\n"
        "wait_condition: job 1280609 finishes the forward solve\n"
        'wait_probe: ["squeue", "-h", "-j", "1280609"]\n'
        "wait_terminal: exit:0\n"
        "resume_brief: read the job log and continue\n",
        encoding="utf-8",
    )


def _promoting_record(
    repository: Path, tree: Path, run_id: str, snapshot: dict[str, object]
) -> dict[str, object]:
    return {
        "run_id": run_id,
        "project": PROJECT,
        "repo": str(repository),
        "worktree": str(tree),
        "base_sha": _git(repository, "rev-parse", "HEAD"),
        "fenced": False,
        "created_at": "2026-12-03T09:00:00Z",
        "repository_tree_snapshot": snapshot,
        "node": {"id": "promoting-node", "write_paths": [DECLARED]},
    }


def test_the_boundary_check_does_not_charge_a_parked_peers_declared_edit(
    home: Path, tmp_path: Path
) -> None:
    """An edit the parked peer declares is that peer's work, not this run's."""
    repository = _repository(tmp_path)
    own_tree = _worktree(repository, tmp_path, "own")
    peer_tree = _worktree(repository, tmp_path, "peer")
    peer_id = "r-parked-peer"
    _park(repository, peer_id, peer_tree)

    snapshot = _repository_tree_snapshot(
        repository, roots=[repository, own_tree, peer_tree]
    )
    record = _promoting_record(repository, own_tree, "r-promoting", snapshot)

    # The peer starts editing a path it declares while it waits.
    (peer_tree / DECLARED).write_text("parked work in flight\n", encoding="utf-8")

    violations = promotion_scope._repository_tree_boundary_violations(
        "r-promoting", record
    )

    assert violations == []


def test_the_worktree_audit_counts_a_parked_runs_tree_as_held(
    home: Path, tmp_path: Path
) -> None:
    """The audit reports the parked tree live-referenced, never reclaimable."""
    repository = _repository(tmp_path)
    peer_tree = _worktree(repository, tmp_path, "peer")
    peer_id = "r-parked-peer"
    _park(repository, peer_id, peer_tree)
    # The audited run is being promoted, so its own pointer is not a peer: the
    # audit names only the parked holder, exactly as the release path does.
    audited_id = "r-audited"
    _park(repository, audited_id, peer_tree)
    (peer_tree / DECLARED).write_text("parked work in flight\n", encoding="utf-8")
    record = {
        "run_id": audited_id,
        "project": PROJECT,
        "repo": str(repository),
        "worktree": str(peer_tree),
        "node": {"id": "audited-node", "write_paths": [DECLARED]},
    }

    audit = promotion_records._worktree_audit(record, None)

    rows = [
        row for row in audit["worktrees"] if row["path"] == str(peer_tree.resolve())
    ]
    assert len(rows) == 1
    assert rows[0]["claimed_by_live_runs"] == [peer_id]
    assert rows[0]["classification"] == "live-referenced"
    assert rows[0]["reclaimable"] is False


def test_promotion_decides_liveness_through_the_wide_claim() -> None:
    """No function in a promotion module reads the phase-gated claim."""
    package = Path(__file__).resolve().parent.parent / "reckon" / "crew"
    offenders: list[str] = []
    for path in sorted(package.glob("promotion*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if name == "_live_worktree_claims":
                offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == []
