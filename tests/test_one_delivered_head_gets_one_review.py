"""One delivered head receives exactly one review of each kind.

A run's review is dispatched from three surfaces — a session's reflex, the
station's sweep and a coordinator's own command — and each decides whether a
review is in flight by reading the live pointers. That decision is a check
followed by an act, so two dispatchers that read before either publishes both
find nothing and both launch.

Measured on 2026-11-23: of 155 review runs dispatched that day, seven node/head pairs
received two or three reviews within fourteen seconds, most within the same
second, and the losing review of each pair reached ``help`` on every pane.

Each case starts real dispatches in separate processes against one delivered run
in a temporary crew home, so the arbitration the kernel provides is what is
measured rather than anything one process can fake. The first runs eight at
once and requires one review; the second kills the winner between claiming the
head and launching, and requires a later dispatch to review the head the dead
winner claimed; the third requires a code review and a figure review of one
head each to receive their own single run.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from reckon.crew import runs

PROJECT = "one-review-fixture"
SESSION = "session-one-review"
RUN = "r-20261123T210000000000-delivered-run"
# The image-capable lane must be unmetered for a figure review to draw on it.
LOCAL_BACKEND = "clive"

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
import os
import sys
import time
from pathlib import Path

args = json.loads(Path(sys.argv[1]).read_text(encoding_hint))
sys.path.insert(0, args["root"])

dispatch_module = importlib.import_module("reckon.crew.dispatch")
reviews = importlib.import_module("reckon.crew.recovery_review_dispatch")
runs_module = importlib.import_module("reckon.crew.runs")

record = json.loads(Path(args["record"]).read_text(encoding_hint))

while not Path(args["go"]).exists():
    time.sleep(0.01)


def launched(*_args, **kwargs):
    # Publish the review run a launch would have created: the arbitration under
    # test is the claim over the head, so the launch is stood in for by the one
    # observable it produces, a live pointer and a run directory for the review.
    if args["claim_signal"]:
        # Hold the dispatcher after it has claimed the head and before the
        # launch publishes anything, so the claim is all the winner leaves.
        Path(args["claim_signal"]).write_text("claimed")
        time.sleep(600)
    review_run_id = kwargs.get("run_id") or runs_module.new_run_id(
        "review-of-" + args["reviewed"]
    )
    pointer = {
        "run_id": review_run_id,
        "project": args["project"],
        "repo": args["repo"],
        "phase": "working",
        "process_alive": False,
        "session": args["session"],
        "node": {"id": "review-of-" + args["reviewed"], "role": "review"},
        "reviewed_run_id": args["reviewed"],
    }
    runs_module._write_json(runs_module.pointer_path(review_run_id), pointer)
    runs_module.run_dir(review_run_id).mkdir(parents=True, exist_ok=True)
    return {"run_id": review_run_id, "worktree": args["repo"], "phase": "working"}


dispatch_module.dispatch = launched


try:
    with runs_module.follower_claim(record["project"], args["session"], delivery="stream"):
        if args["kind"] == "figure":
            report = reviews._dispatch_figure_review_for_run(
                record,
                args["images"],
                config=args["config"],
                launcher=launched,
                allow_unreconciled_runs=True,
                prefer_local=False,
                dry_run=False,
            )
        else:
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
        "node": {"id": RUN + "-node", "plan": "fixture", "section": "s49"},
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

    script = tmp_path / "dispatch_child.py"
    script.write_text(CHILD, encoding="utf-8")
    return {
        "home": home,
        "repo": repo,
        "head": head,
        "record_path": record_path,
        "script": script,
        "worktrees": tmp_path / "worktrees",
        "go": tmp_path / "go",
        "out_root": tmp_path / "children",
        "tmp_path": tmp_path,
    }


def _spawn(
    world: dict[str, Any],
    name: str,
    *,
    kind: str = "text",
    images: list[str] | None = None,
    claim_signal: Path | None = None,
) -> subprocess.Popen[bytes]:
    """Start one dispatch in its own interpreter, held at the go file."""
    run_dir = world["out_root"] / name
    run_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "out": str(run_dir / "out.json"),
        "args": str(run_dir / "args.json"),
    }
    payload = {
        "root": str(Path(__file__).resolve().parents[1]),
        "record": str(world["record_path"]),
        "config": CONFIG,
        "project": PROJECT,
        "repo": str(world["repo"]),
        "reviewed": RUN,
        "session": SESSION,
        "worktrees": str(world["worktrees"]),
        "go": str(world["go"]),
        "kind": kind,
        "images": list(images or ()),
        "claim_signal": str(claim_signal) if claim_signal else "",
        **paths,
    }
    Path(paths["args"]).write_text(json.dumps(payload), encoding="utf-8")
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    environment["RECKON_HOME"] = str(world["home"])
    environment["RECKON_WATCH_ARMING"] = "off"
    return subprocess.Popen(
        [sys.executable, str(world["script"]), paths["args"]],
        cwd=world["repo"],
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _release(world: dict[str, Any]) -> None:
    """Let every spawned child past its wait."""
    world["go"].write_text("go", encoding="utf-8")


def _collect(
    world: dict[str, Any], processes: dict[str, subprocess.Popen[bytes]]
) -> dict[str, dict[str, Any]]:
    """Wait for each child and read the report it wrote."""
    reports: dict[str, Any] = {}
    deadline = time.monotonic() + 240
    for process in processes.values():
        remaining = max(1.0, deadline - time.monotonic())
        process.wait(timeout=remaining)
    for name in processes:
        out = world["out_root"] / name / "out.json"
        reports[name] = json.loads(out.read_text(encoding="utf-8"))
    return reports


def _dispatched(reports: dict[str, dict[str, Any]]) -> list[str]:
    """The review run ids the children reported launching."""
    launched: list[str] = []
    for name, payload in reports.items():
        assert payload["ok"], f"{name} failed: {payload.get('error')}"
        report = payload["report"]
        if report.get("dispatched"):
            launched.append(str(report.get("review_run_id") or ""))
    return launched


def _refusals(reports: dict[str, dict[str, Any]]) -> list[str]:
    """The reasons the children that launched nothing answered with."""
    return [
        str(payload["report"].get("reason") or "")
        for payload in reports.values()
        if not payload["report"].get("dispatched")
    ]


def _review_pointers() -> list[str]:
    """The live pointers this fixture's dispatches created for the review run."""
    return sorted(
        str(record["run_id"])
        for record in runs.list_live(project=PROJECT)
        if str(record["run_id"]) != RUN
    )


def _review_run_directories() -> list[str]:
    """The run directories on disk, apart from the delivered run's own.

    The directories are the launcher's own footprint, so a review that was
    launched without a child reporting it still shows here. Counting only what
    the children returned would let a review that published and then failed to
    report pass as a single review.
    """
    return sorted(path.name for path in runs.runs_dir().iterdir() if path.name != RUN)


def test_eight_concurrent_dispatches_make_one_review(
    world: dict[str, Any],
) -> None:
    """Eight dispatchers racing one head produce one review, and name it."""
    processes = {f"code-{index}": _spawn(world, f"code-{index}") for index in range(8)}
    _release(world)
    reports = _collect(world, processes)

    launched = _dispatched(reports)
    assert len(launched) == 1, reports
    winner = launched[0]
    assert winner

    # The delivered head has one review: one run directory on disk, one live
    # pointer naming it, and that pointer belongs to the delivered run.
    directories = _review_run_directories()
    assert len(directories) == 1, (directories, reports)
    assert _review_pointers() == directories
    assert winner in directories
    assert runs.run_dir(winner).is_dir()
    reviewed = {
        str(record.get("reviewed_run_id"))
        for record in runs.list_live(project=PROJECT)
        if str(record["run_id"]) == winner
    }
    assert reviewed == {RUN}, reviewed

    # The seven that launched nothing refused, and each names the review that won.
    refusals = _refusals(reports)
    assert len(refusals) == 7, reports
    for reason in refusals:
        assert winner in reason, reason


def test_a_dead_winners_claim_does_not_hold_the_head(
    world: dict[str, Any],
) -> None:
    """A dispatcher killed after claiming the head does not fence it."""
    from reckon.crew.recovery_review_dispatch import _review_head_claim_path

    claimed = world["tmp_path"] / "claimed"
    process, _signal_path = _release_and_wait(world, claimed)
    claim = _review_head_claim_path(PROJECT, RUN, world["head"], "")
    assert claim.exists(), claim

    os.kill(process.pid, signal.SIGKILL)
    process.wait(timeout=60)

    # The dead winner's claim is still on disk and must not fence the head: a
    # later dispatch reclaims it and reviews the run.
    assert claim.exists(), "the winner's claim vanished with its process"
    later = {"later": _spawn(world, "later")}
    reports = _collect(world, later)

    launched = _dispatched(reports)
    assert len(launched) == 1, reports
    assert _review_run_directories() == launched
    assert _review_pointers() == launched
    assert not claim.exists(), "the reclaimed claim was left behind"


def _release_and_wait(
    world: dict[str, Any], signal_path: Path
) -> tuple[subprocess.Popen[bytes], Path]:
    """Spawn the claim-holding child and wait until it reaches its launch."""
    process = _spawn(world, "claim-holder", claim_signal=signal_path)
    _release(world)
    deadline = time.monotonic() + 120
    while not signal_path.exists() and time.monotonic() <= deadline:
        time.sleep(0.02)
    assert signal_path.exists(), "the claim-holding dispatch never reached its launch"
    return process, signal_path


def test_a_code_review_and_a_figure_review_each_get_one(
    world: dict[str, Any],
) -> None:
    """The two review kinds of one head claim separately and do not refuse."""
    image = "docs/figures/fixture/one.svg"
    processes = {
        "code-a": _spawn(world, "code-a"),
        "code-b": _spawn(world, "code-b"),
        "figure-a": _spawn(world, "figure-a", kind="figure", images=[image]),
        "figure-b": _spawn(world, "figure-b", kind="figure", images=[image]),
    }
    _release(world)
    reports = _collect(world, processes)

    launched: dict[str, list[str]] = {"text": [], "figure": []}
    for name, payload in reports.items():
        assert payload["ok"], f"{name} failed: {payload.get('error')}"
        report = payload["report"]
        if report.get("dispatched"):
            launched["figure" if name.startswith("figure") else "text"].append(
                str(report.get("review_run_id") or "")
            )
    assert len(launched["text"]) == 1, reports
    assert len(launched["figure"]) == 1, reports
    assert launched["text"] != launched["figure"]
    expected = sorted(launched["text"] + launched["figure"])
    assert _review_run_directories() == expected
    assert _review_pointers() == expected
