"""A composed run review replays its gate from the delivered revision."""

from __future__ import annotations

import copy
import importlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from reckon import _worker_fence, nested_launch
from reckon.crew import dispatch_admission, recovery_review_dispatch, runs
from tests.test_an_absolute_scheduler_call_runs_fenced import _carried_fence
from tests.test_scoring_dispatches_its_review import CONFIG

PROJECT = "sample"
SUBJECT = "r-delivered-subject"
TEST_PATH = "tests/test_delivered_content.py"
TEST_CONTENT = "def test_delivered_content():\n    assert 42 == 42\n"


def _git(tree: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(tree), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def delivered(tmp_path, monkeypatch):
    home = tmp_path / "home"
    config = home / ".config/reckon"
    config.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("RECKON_HOME", str(config))
    monkeypatch.setenv("RECKON_RUN_STORE", str(tmp_path / "store"))
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    monkeypatch.setenv("RECKON_WATCH_ARMING", "off")
    for key in (
        nested_launch.SHIM_REAL_DIRECTORY_ENV,
        nested_launch.SHIM_HOME_ENV,
        nested_launch.WORKER_FENCE_ENV,
        "RECKON_RUN_ID",
        "RECKON_SESSION_ID",
    ):
        monkeypatch.delenv(key, raising=False)
    node_tmp = tmp_path / "node-tmp"
    node_tmp.mkdir()
    monkeypatch.setattr(_worker_fence, "NODE_TMP_ROOT", node_tmp)
    monkeypatch.setattr(_worker_fence, "create_node_tmp_runtime_paths", list)
    repo = home / "Code/project"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "docs").mkdir()
    (repo / "seed.txt").write_text("seed\n")
    _git(repo, "add", "seed.txt")
    _git(repo, "commit", "-qm", "chore: seed", "-m", "Seed the repository.")
    base = _git(repo, "rev-parse", "HEAD")
    tree = tmp_path / "delivered"
    _git(repo, "worktree", "add", "--detach", str(tree), base)
    added = tree / TEST_PATH
    added.parent.mkdir()
    added.write_text(TEST_CONTENT)
    _git(tree, "add", TEST_PATH)
    _git(
        tree,
        "commit",
        "-qm",
        "test: delivered content",
        "-m",
        "Add the delivered gate.",
    )
    head = _git(tree, "rev-parse", "HEAD")
    assert not (repo / TEST_PATH).exists()
    assert _git(repo, "show", f"{head}:{TEST_PATH}") == TEST_CONTENT.strip()
    (config / "mounts.json").write_text(json.dumps({PROJECT: str(repo / "docs")}))
    manifest = runs.run_dir(SUBJECT) / "manifest.md"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        f"node: delivered-content\nstatus: complete\ncommits: [{head}]\n"
        f"tests: {sys.executable} -m pytest {TEST_PATH}\n"
    )
    record = {
        "run_id": SUBJECT,
        "project": PROJECT,
        "repo": str(repo),
        "worktree": str(tree),
        "base_sha": base,
        "phase": "working",
        "process_alive": False,
        "manifest_path": str(manifest),
        "session": "review-session",
        "backend": "alpha",
        "launch": "cli",
        "node": {"id": "delivered-content", "role": "implement", "time_budget": "20m"},
    }
    runs._write_json(runs.pointer_path(SUBJECT), record)
    dispatch = importlib.import_module("reckon.crew.dispatch")

    def create_worktree(root, session, worker, revision):
        target = tmp_path / "reviews" / worker
        _git(root, "worktree", "add", "--detach", str(target), revision)
        return {
            "path": str(target),
            "base": revision,
            "base_sha": _git(target, "rev-parse", "HEAD"),
        }

    monkeypatch.setattr(dispatch, "_create_worktree", create_worktree)
    return {
        "repo": repo,
        "head": head,
        "record": record,
        "home": home,
        "manifest": manifest,
        "tmp": tmp_path,
    }


def _compose(delivered, monkeypatch, *, queued=False):
    dispatch = importlib.import_module("reckon.crew.dispatch")
    if queued:

        def hold(**kwargs):
            raise dispatch.LaneHeld({"state": "held", "reason": "fixture lane held"})

        monkeypatch.setattr(dispatch, "dispatch", hold)
    config = copy.deepcopy(CONFIG)
    config["backends"]["alpha"].update(sandbox="read-only", execution_capable=True)
    with runs.follower_claim(PROJECT, "review-session", delivery="stream"):
        return recovery_review_dispatch.dispatch_review_for_run(
            delivered["record"],
            config=config,
            launcher=lambda *args, **kwargs: os.getpid(),
        )


def test_a_review_replay_tree_contains_the_delivered_test(delivered, monkeypatch):
    report = _compose(delivered, monkeypatch)
    assert report["dispatched"], json.dumps(report, indent=2)
    review = runs.read_pointer(report["review_run_id"])
    tree = Path(review["worktree"])
    assert (tree / TEST_PATH).is_file(), (
        f"review replay tree lacks {TEST_PATH}; tree head={_git(tree, 'rev-parse', 'HEAD')}; "
        f"reviewed head={delivered['head']}"
    )
    assert (tree / TEST_PATH).read_text() == TEST_CONTENT
    assert _git(tree, "rev-parse", "HEAD") == delivered["head"]
    replay = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", TEST_PATH],
        cwd=tree,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={**os.environ, "PYTEST_ADDOPTS": ""},
    )
    assert replay.returncode == 0, replay.stdout + replay.stderr
    print(
        f"REPLAY: delivered file present; reviewed head={delivered['head']}; 1 passed"
    )


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="bubblewrap is not installed")
def test_a_review_compute_gate_is_admitted_by_its_fence(delivered, monkeypatch):
    gate = "sbatch --partition=all_debug --wrap=true"
    manifest = delivered["manifest"]
    manifest.write_text(
        manifest.read_text().replace(
            f"tests: {sys.executable} -m pytest {TEST_PATH}", f"tests: {gate}"
        )
    )
    scheduler = delivered["tmp"] / "scheduler"
    scheduler.mkdir()
    executable = scheduler / "sbatch"
    executable.write_text("""#!/bin/sh
printf '%s\\0' "$@" > "$REPLAY_SUBMISSION"
""")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(scheduler) + os.pathsep + os.environ["PATH"])
    report = _compose(delivered, monkeypatch)
    assert report["dispatched"], json.dumps(report, indent=2)
    review = runs.read_pointer(report["review_run_id"])
    run = Path(review["manifest_path"]).parent
    run.mkdir(parents=True, exist_ok=True)
    receipt = run / "submission.bin"
    roots = dispatch_admission._fence_write_roots(
        backend={"launch": "cli", "command": "true", "sandbox": "read-only"},
        repository=str(delivered["repo"]),
        run_directory=str(run),
        manifest_path=review["manifest_path"],
        worktree=review["worktree"],
        declared_write_paths=review["node"]["write_paths"],
    )
    (delivered["tmp"] / "scratch" / review["run_id"]).mkdir(parents=True, exist_ok=True)
    argv = _worker_fence.fence_argv(
        ["/bin/sh", "-c", gate],
        home=delivered["home"],
        worktree=review["worktree"],
        manifest_path=review["manifest_path"],
        writable_directories=roots,
    )
    result = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=review["worktree"],
        env={
            **os.environ,
            "RECKON_SHIM_PYTHON": sys.executable,
            "REPLAY_SUBMISSION": str(receipt),
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert receipt.exists(), "submission never reached the scheduler"
    received = [word.decode() for word in receipt.read_bytes().split(b"\0") if word]
    assert "--partition=all_debug" in received
    assert _carried_fence(received) is not None, received
    print("SUBMISSION: all_debug admitted; scheduler received task with review fence")


def test_a_queued_review_keeps_the_delivered_base(delivered, monkeypatch):
    report = _compose(delivered, monkeypatch, queued=True)
    assert report.get("queued"), json.dumps(report, indent=2)
    queued = runs.read_pointer(report["queued"]["run_id"])
    revision = queued["dispatch_options"].get("base", "HEAD")
    assert revision == delivered["head"]
    assert (
        _git(delivered["repo"], "show", f"{revision}:{TEST_PATH}")
        == TEST_CONTENT.strip()
    )


def test_the_printed_review_dispatch_names_the_delivered_base(delivered):
    fields = recovery_review_dispatch._review_dispatch_fields(delivered["record"])
    argv = recovery_review_dispatch._review_dispatch_tokens(fields, ["--local"])
    assert "--base" in argv
    assert argv[argv.index("--base") + 1] == delivered["head"]
