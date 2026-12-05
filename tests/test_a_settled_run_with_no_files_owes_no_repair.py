"""A settled run whose files are gone owes no workspace repair.

A promoted run keeps a "repair workspace release" obligation while its record
names a worktree and the release reader cannot account for that worktree's
manifest. A promoted run whose worktree, run directory and live pointer have
all left names a worktree that holds nothing, and the reader looked for the
manifest first: with the run directory gone it refused "the manifest is
unreadable or does not belong to this attempt" and raised the repair for a run
that had nothing left to repair. A repair naming nothing to repair keeps a
coordinator from ending its turn and teaches it to acknowledge real
obligations.

The worktree is what a workspace release frees, so its absence is the whole
answer: a run that holds no tree owes no release whatever its record says. A
run whose tree survives and holds work the release cannot account for still
owes the repair, and that repair names the tree.

Every case synthesises its own repository, worktree, pointer and ledger under a
temporary configuration home, and the last test asserts the workstation's real
pointer directory is untouched, because an isolated read does not prove an
isolated write.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reckon import crew, ledger
from reckon.crew import recovery
from tests.helpers.git import git as _git

PROJECT = "settled-run-no-files-fixture"


@pytest.fixture(autouse=True)
def real_pointer_directory_is_not_a_fixture_target() -> None:
    """No case may reach the workstation's real crew pointer directory."""
    real_live = Path.home() / ".config" / "reckon" / "crew" / "live"
    before = set(real_live.glob("*.json")) if real_live.exists() else set()
    yield
    after = set(real_live.glob("*.json")) if real_live.exists() else set()
    assert after == before


@pytest.fixture()
def repository(home: Path) -> Path:
    """A real repository with one seed commit and its mount registered."""
    root = home.parent / "repo"
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "worker@example.invalid")
    _git(root, "config", "user.name", "Worker")
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(root, "add", "seed.txt")
    _git(root, "commit", "-q", "-m", "test: seed the repository")
    (home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _worktree(repository: Path, home: Path, base: str, name: str) -> Path:
    tree = home.parent / "worktrees" / name
    tree.parent.mkdir(parents=True, exist_ok=True)
    _git(repository, "worktree", "add", "--detach", "--quiet", str(tree), base)
    return tree


def _pointer(
    repository: Path,
    home: Path,
    tree: Path,
    *,
    run_id: str,
) -> dict:
    """Write the run's manifest and return the pointer that names it."""
    manifest = home.parent / "run" / run_id / "manifest.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        f"node: {run_id}-node\nstatus: complete\ncommits: none\nchanged_paths: none\n",
        encoding="utf-8",
    )
    return {
        "run_id": run_id,
        "project": PROJECT,
        "repo": str(repository),
        "worktree": str(tree),
        "base_sha": _git(repository, "rev-parse", "HEAD"),
        "manifest_path": str(manifest),
        "role": "implement",
        "phase": "working",
        "created_at": datetime.now(UTC).isoformat(),
        "node": {"id": f"{run_id}-node", "role": "implement"},
    }


def _promoted_row(repository: Path, run_id: str, revision: str) -> None:
    """The ledger row a promotion writes: the run is settled on the branch."""
    row = ledger.run_path(PROJECT, run_id, str(repository))
    row.parent.mkdir(parents=True, exist_ok=True)
    row.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "project": PROJECT,
                "commits": [revision],
                "promoted_revision": revision,
                "gate": "passed",
            }
        ),
        encoding="utf-8",
    )


def test_a_promoted_run_whose_files_are_gone_is_settled(
    repository: Path, home: Path
) -> None:
    """A run with no worktree, run directory or live pointer owes no repair."""
    base = _git(repository, "rev-parse", "HEAD")
    tree = _worktree(repository, home, base, "gone-run")
    run_id = "r-promoted-files-gone"
    pointer = _pointer(repository, home, tree, run_id=run_id)
    _promoted_row(repository, run_id, base)

    # The worktree, the run directory holding the manifest, and the live
    # pointer all leave, exactly as they do once a promoted run is released.
    _git(repository, "worktree", "remove", "--force", str(tree))
    Path(pointer["manifest_path"]).unlink()
    assert not tree.exists()
    assert not Path(pointer["manifest_path"]).exists()
    assert not crew.pointer_path(run_id).exists()

    verdict = recovery.classify_pointer(dict(pointer), now_seconds=time.time())

    assert verdict["classification"] in {"promoted", "recorded"}
    assert "repair workspace release" not in str(verdict.get("next_action") or "")


def test_a_promoted_run_whose_tree_holds_a_change_owes_the_repair(
    repository: Path, home: Path
) -> None:
    """A surviving worktree with uncommitted work still owes the repair."""
    base = _git(repository, "rev-parse", "HEAD")
    tree = _worktree(repository, home, base, "dirty-run")
    run_id = "r-promoted-tree-dirty"
    pointer = _pointer(repository, home, tree, run_id=run_id)
    _promoted_row(repository, run_id, base)

    (tree / "left-behind.txt").write_text("uncommitted work\n", encoding="utf-8")

    verdict = recovery.classify_pointer(dict(pointer), now_seconds=time.time())

    assert verdict["classification"] == "unreadable"
    repair = str(verdict.get("next_action") or "")
    assert repair.startswith("repair workspace release")
    assert str(tree) in repair
    assert "left-behind.txt" in repair
