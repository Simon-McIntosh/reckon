"""A carried delivery is judged only on the paths the run's own commits changed.

A run that merged the primary branch in carries the primary's earlier changes in
its base-to-head difference. When the primary later changed those paths again,
the survival check read the run's delivery as dropped and refused to settle a
run whose head the branch already held. Only the run's own commits, the
non-merge commits on its head's first-parent line, are its delivery.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from reckon.crew import queue_landing, recovery_classification
from tests.helpers.git import git as _git


def _commit(repo: Path, name: str, text: str, message: str) -> str:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    repo = tmp_path / "repo"
    repo.mkdir()
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
    ):
        _git(repo, *arguments)
    base = _commit(repo, "seed.txt", "seed\n", "test: seed")
    # The run branches from the base and makes its own change.
    _git(repo, "checkout", "-q", "-b", "run")
    _commit(repo, "src/own.py", "VALUE = 1\n", "feat: the run's own change")
    # The primary moves on, and the run merges it in.
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "src/peer.py", "PEER = 1\n", "feat: a peer change on main")
    _git(repo, "checkout", "-q", "run")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main into the run", "main")
    head = _git(repo, "rev-parse", "HEAD")
    # The run lands, and the primary later rewrites the peer's file.
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "land the run", head)
    primary = _commit(repo, "src/peer.py", "PEER = 2\n", "feat: the peer moves on")
    monkeypatch.setattr(
        recovery_classification, "_head_on_primary_branch", lambda *_a: True
    )
    return {"repo": repo, "base": base, "head": head, "primary": primary}


def test_a_merged_in_primary_change_is_not_the_runs_delivery(history) -> None:
    pointer = {"repo": str(history["repo"]), "base_sha": history["base"]}

    carried, reason = queue_landing._primary_carries_the_delivery(
        pointer, history["head"], history["primary"]
    )

    assert carried == "carried", reason


def test_the_runs_own_change_dropped_on_main_is_still_refused(history) -> None:
    repo = history["repo"]
    primary = _commit(repo, "src/own.py", "VALUE = 0\n", "revert: drop the run's value")
    pointer = {"repo": str(repo), "base_sha": history["base"]}

    carried, reason = queue_landing._primary_carries_the_delivery(
        pointer, history["head"], primary
    )

    assert carried == "removed"
    assert "src/own.py" in reason
    assert "src/peer.py" not in reason
