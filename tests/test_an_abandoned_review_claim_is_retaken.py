"""A review claim its holder abandoned does not fence the head.

One review of one delivered head is composed under an exclusive claim. A
dispatcher that finds the claim held refuses, naming the review the holder
launched. A holder that dies is recognised because its pid no longer runs, and
its claim is moved aside. A holder that lives but whose dispatch ended without
launching a review is not recognised that way: its pid answers alive, it named
no review, and every later dispatch of the head is refused for as long as the
process lives.

Measured on 2026-11-30: a station process claimed the review of a delivered head
and named no review run; every later dispatch of that head was refused for 49
minutes because the claim's pid was alive.

Each case runs a real dispatch against one delivered run in a temporary crew
home. The first writes a live holder's claim that names no review and is older
than the launch bound, and requires the next dispatch to take the head and
launch; the second writes the same claim younger than the bound and requires it
honoured though the holder has no launch in flight; the third holds the claim in
a live dispatcher stopped inside its launch and requires the second dispatch
this refuses naming that holder; the fourth names the review a claim launched
and requires the refusal to name that review.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from reckon.crew import runs

PROJECT = "review-claim-fixture"
SESSION = "session-review-claim"
RUN = "r-20261130T050000000000-delivered-run"
LOCAL_BACKEND = "alpha"

BACKEND = {
    "launch": "cli",
    "command": "codex",
    "model": "some-model",
    "effort": "high",
    "sandbox": "worktree-full",
    "session_reuse": False,
    "time_budget": "25m",
    "input_modalities": ["text", "image"],
}

CONFIG: dict[str, Any] = {
    "default_backend": LOCAL_BACKEND,
    "local_backend": LOCAL_BACKEND,
    "backends": {LOCAL_BACKEND: dict(BACKEND)},
    "roles": {"implement": {}, "review": {}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}


CHILD = r"""
import importlib
import json
import sys
import time
from pathlib import Path

args = json.loads(Path(sys.argv[1]).read_text(encoding_hint))
sys.path.insert(0, args["root"])

reviews = importlib.import_module("reckon.crew.recovery_review_dispatch")
runs_module = importlib.import_module("reckon.crew.runs")
dispatch_module = importlib.import_module("reckon.crew.dispatch")

record = json.loads(Path(args["record"]).read_text(encoding_hint))

while not Path(args["go"]).exists():
    time.sleep(0.01)


def launched(*_args, **kwargs):
    # Hold the dispatcher inside its launch, after it has claimed the head and
    # the review run is published, so a second dispatch races a real launch.
    Path(args["claim_signal"]).write_text("launched")
    time.sleep(600)
    return {"run_id": kwargs.get("run_id"), "phase": "working"}


dispatch_module.dispatch = launched


try:
    with runs_module.follower_claim(args["project"], args["session"], delivery="stream"):
        report = reviews.dispatch_review_for_run(
            record,
            config=args["config"],
            launcher=launched,
        )
    payload = {"ok": True, "report": report}
except BaseException as exc:
    payload = {"ok": False, "error": type(exc).__name__ + ": " + str(exc)}

Path(args["out"]).write_text(json.dumps(payload, default=str))
""".replace("encoding_hint", '"utf-8"')


def _git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A temporary crew home and one delivered run whose head is a git commit."""
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_WATCH_ARMING", "off")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "worker@example.invalid")
    _git(repo, "config", "user.name", "Worker")
    _git(repo, "add", "value.py")
    _git(repo, "commit", "-qm", "feat: seed", "-m", "Seed the fixture repository.")
    head = _git(repo, "rev-parse", "HEAD")

    (home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repo / "docs")}), encoding="utf-8"
    )
    manifest = home / "manifests" / f"{RUN}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        f"node: {RUN}\nstatus: complete\ncommits: [{head}]\n", encoding="utf-8"
    )
    record = {
        "run_id": RUN,
        "project": PROJECT,
        "repo": str(repo),
        "worktree": str(repo),
        "manifest_path": str(manifest),
        "node": {"id": RUN + "-node", "plan": "fixture", "section": "core"},
        "backend": LOCAL_BACKEND,
        "launch": "cli",
        "argv": ["codex"],
        "phase": "starting",
        "process_alive": False,
        "session": SESSION,
    }
    runs._write_json(runs.pointer_path(RUN), record)
    record_path = tmp_path / "record.json"
    record_path.write_text(json.dumps(record), encoding="utf-8")
    return {
        "home": home,
        "repo": repo,
        "head": head,
        "record_path": record_path,
        "worktrees": tmp_path / "worktrees",
        "go": tmp_path / "go",
        "out_root": tmp_path / "children",
        "tmp_path": tmp_path,
    }


def _held_claim(
    world: dict[str, Any],
    *,
    age_seconds: float,
    review_run_id: str | None = None,
    pid: int | None = None,
    process_start_time: str | None = None,
) -> Path:
    """Write the claim a live holder leaves over this head."""
    from reckon.crew.dispatch_claims import _process_start_time
    from reckon.crew.recovery_review_dispatch import _review_head_claim_path

    path = _review_head_claim_path(PROJECT, RUN, world["head"], "")
    path.parent.mkdir(parents=True, exist_ok=True)
    created = datetime.now(UTC) - timedelta(seconds=age_seconds)
    path.write_text(
        json.dumps(
            {
                "run_id": RUN,
                "project": PROJECT,
                "head": world["head"],
                "rubric": "",
                "review_run_id": review_run_id,
                "pid": os.getpid() if pid is None else pid,
                "process_start_time": (
                    _process_start_time(os.getpid())
                    if process_start_time is None
                    else process_start_time
                ),
                "created_at": created.isoformat(timespec="microseconds"),
            }
        ),
        encoding="utf-8",
    )
    return path


def _dispatch(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Dispatch the text review in this process, standing in for the launch."""
    import importlib

    from reckon.crew import recovery_review_dispatch as reviews

    dispatch_module = importlib.import_module("reckon.crew.dispatch")

    record = json.loads(world["record_path"].read_text(encoding="utf-8"))
    launched: list[dict[str, Any]] = []

    def launcher(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        review_run_id = kwargs.get("run_id") or runs.new_run_id("review-of-" + RUN)
        pointer = {
            "run_id": review_run_id,
            "project": PROJECT,
            "repo": str(world["repo"]),
            "phase": "working",
            "process_alive": False,
            "session": SESSION,
            "node": {"id": "review-of-" + RUN, "role": "working"},
            "reviewed_run_id": RUN,
        }
        runs._write_json(runs.pointer_path(review_run_id), pointer)
        runs.run_dir(review_run_id).mkdir(parents=True, exist_ok=True)
        launched.append({"run_id": review_run_id})
        return {
            "run_id": review_run_id,
            "worktree": str(world["repo"]),
            "phase": "working",
        }

    # The launch itself is stood in for, so a dispatch is not routed through a
    # real plan or a real backend; the arbitration under test is the claim.
    monkeypatch.setattr(dispatch_module, "dispatch", launcher)
    with runs.follower_claim(PROJECT, SESSION, delivery="stream"):
        report = reviews.dispatch_review_for_run(
            record,
            config=CONFIG,
            launcher=launcher,
        )
    report = dict(report)
    report["_launched"] = launched
    return report


def _launch_bound() -> float:
    from reckon.crew.recovery_liveness import STRANDED_LAUNCH_BOUND_SECONDS

    return float(STRANDED_LAUNCH_BOUND_SECONDS)


def test_an_old_live_claim_naming_no_review_is_taken(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live holder that named no review, older than the bound, is reclaimed."""
    claim = _held_claim(world, age_seconds=_launch_bound() + 60)

    report = _dispatch(world, monkeypatch)

    assert report.get("dispatched") is True, report
    assert report.get("review_run_id"), report
    assert not claim.exists(), "the abandoned claim was left in place"
    reclaimed = sorted(claim.parent.glob(claim.name + ".reclaimed-*"))
    assert reclaimed, "the abandoned claim was not moved aside"
    assert [entry["run_id"] for entry in report["_launched"]] == [
        report["review_run_id"]
    ], report


def test_a_young_live_claim_naming_no_review_is_honoured(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live holder inside the launch window is honoured though unnamed."""
    claim = _held_claim(world, age_seconds=5)

    report = _dispatch(world, monkeypatch)

    assert report.get("dispatched") is False, report
    assert report.get("refused") is True, report
    assert str(os.getpid()) in str(report.get("reason") or ""), report
    assert claim.exists(), "a young claim naming no review was moved aside"
    assert report.get("_launched") == [], report


def test_a_holder_inside_its_launch_is_honoured(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live dispatcher stopped inside its launch refuses the second one."""
    from reckon.crew.recovery_review_dispatch import _review_head_claim_path

    script = world["tmp_path"] / "child.py"
    script.write_text(CHILD, encoding="utf-8")
    signal_path = world["tmp_path"] / "launched"
    args_path = world["tmp_path"] / "child-args.json"
    out_path = world["tmp_path"] / "out.json"
    args_path.write_text(
        json.dumps(
            {
                "root": str(Path(__file__).resolve().parents[1]),
                "record": str(world["record_path"]),
                "config": CONFIG,
                "project": PROJECT,
                "session": SESSION,
                "go": str(world["go"]),
                "claim_signal": str(signal_path),
                "out": str(out_path),
            }
        ),
        encoding="utf-8",
    )
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    environment["RECKON_HOME"] = str(world["home"])
    environment["RECKON_WATCH_ARMING"] = "off"
    with (world["tmp_path"] / "child-stderr.log").open("w") as child_stderr:
        child = subprocess.Popen(
            [sys.executable, str(script), str(args_path)],
            cwd=world["repo"],
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=child_stderr,
        )
    try:
        world["go"].write_text("go", encoding="utf-8")
        deadline = time.monotonic() + 120
        while not signal_path.exists() and time.monotonic() <= deadline:
            time.sleep(0.02)
        assert signal_path.exists(), "the child never reached its launch"
        claim = _review_head_claim_path(PROJECT, RUN, world["head"], "")
        assert claim.exists(), claim

        report = _dispatch(world, monkeypatch)

        assert report.get("dispatched") is False, report
        assert report.get("refused") is True, report
        assert str(child.pid) in str(report.get("reason") or ""), report
    finally:
        if child.poll() is None:
            os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=60)


def test_a_claim_naming_its_review_refuses_naming_that_run(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A claim that named its review refuses a second dispatch by that name."""
    review_run_id = "r-20261130T050100000000-review-of-delivered"
    claim = _held_claim(
        world, age_seconds=_launch_bound() + 60, review_run_id=review_run_id
    )

    report = _dispatch(world, monkeypatch)

    assert report.get("dispatched") is False, report
    assert report.get("refused") is True, report
    assert review_run_id in str(report.get("reason") or ""), report
    assert claim.exists(), "a claim naming its review was moved aside"
