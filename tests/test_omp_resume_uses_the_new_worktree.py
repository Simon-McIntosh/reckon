"""An Omp re-review can continue after its earlier worktree is released."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from reckon import _backends, crew
from tests import test_session_resumes_only_its_own_task as tasks

repo = tasks.repo

SESSION_ID = "01a25934-0619-7000-ac77-68d7c563f49e"
OMP_CONFIG = {
    **tasks.CONFIG,
    "backends": {
        "alpha": {
            **tasks.CONFIG["backends"]["alpha"],
            "command": "omp",
            "model": "local/fixture-model",
            "harness_home_files": [],
        }
    },
}


def _review(home: Path, repo: Path, node_id: str = "review-of-subject-node") -> dict:
    node = tasks._node(node_id, home, role="review")
    node.manifest_path = str(home / node_id / "manifest.md")
    return crew.dispatch(
        node=node,
        project="proj",
        repo=repo,
        config=OMP_CONFIG,
        session=f"coordinator-{node_id}",
        member="worker-a",
        launcher=lambda *args, **kwargs: 999991,
    )


def _record_session(record: dict) -> Path:
    Path(record["log_path"]).write_text(
        json.dumps({"type": "session", "id": SESSION_ID})
        + "\n"
        + json.dumps({"type": "agent_end", "messages": []})
        + "\n"
    )
    observed = crew.observe(record["run_id"])
    assert observed["session_id"] == SESSION_ID
    assert observed["phase"] == "complete"
    harness = _backends.harness_home("omp", Path(record["manifest_path"]).parent)
    path = (
        harness
        / "agent"
        / "sessions"
        / "earlier-worktree"
        / f"saved_{SESSION_ID}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"type": "title", "title": "earlier review"})
        + "\n"
        + json.dumps({"type": "session", "id": SESSION_ID, "cwd": record["worktree"]})
        + "\n"
        + json.dumps(
            {
                "type": "message",
                "message": {"role": "user", "content": "earlier review"},
            }
        )
        + "\n"
    )
    return path


def _remove_worktree(repo: Path, record: dict) -> None:
    removed = subprocess.run(
        ["git", "-C", str(repo), "worktree", "remove", record["worktree"]],
        capture_output=True,
        text=True,
        check=False,
    )
    assert removed.returncode == 0, removed.stderr
    assert not Path(record["worktree"]).exists()


@pytest.mark.parametrize("remove_directory", [True, False])
def test_a_re_review_resumes_from_its_available_directory(
    home: Path, repo: Path, remove_directory: bool
) -> None:
    first = _review(home, repo)
    transcript = _record_session(first)
    original = transcript.read_bytes()
    if remove_directory:
        _remove_worktree(repo, first)
    again = _review(home, repo, "review-of-subject-node-abcdefabcdef")
    argv = again["argv"]
    resumed = argv[argv.index("--resume") + 1]
    if remove_directory:
        new_home = _backends.harness_home("omp", Path(again["manifest_path"]).parent)
        copied = new_home / transcript.relative_to(transcript.parents[3])
        assert resumed == str(copied)
        assert copied.read_bytes() == original
    else:
        assert resumed == SESSION_ID
    assert again["session_id"] == SESSION_ID
    assert again["session_withheld"] is None
    assert transcript.read_bytes() == original


def test_an_unavailable_transcript_starts_fresh_and_names_its_removed_directory(
    home: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _review(home, repo)
    transcript = _record_session(first)
    original = transcript.read_bytes()
    _remove_worktree(repo, first)
    resolve = Path.resolve

    def unavailable(path: Path, strict: bool = False) -> Path:
        if strict and path.name == transcript.name and path != transcript:
            raise FileNotFoundError("the copied transcript is no longer available")
        return resolve(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", unavailable)
    again = _review(home, repo, "review-of-subject-node-abcdefabcdef")

    assert "--resume" not in again["argv"]
    assert again["session_id"] is None
    assert again["session_withheld"]["session_id"] == SESSION_ID
    assert first["worktree"] in again["session_withheld"]["reason"]
    assert "starting fresh" in again["session_withheld"]["reason"]
    assert transcript.read_bytes() == original
