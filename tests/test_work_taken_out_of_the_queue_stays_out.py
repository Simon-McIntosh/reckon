"""Work a coordinator takes out of the queue stays out.

A dropped request and a stopped run are both a decision that a plan section
must not be worked on again until a coordinator says so. The service's fill
re-reads a plan whenever its file moves, so a section removed only by the
absence of a request is filed again the next time the plan is edited — under a
session that never asked for it. These cases hold the fill to the removal
instead: on a temporary crew home and repository whose flight settings turn the
fill on for the project, a section whose request was dropped and a section whose
run was stopped get no request after two full passes, one of them after the plan
file was edited, and each is queued once a coordinator dispatches it explicitly.
The plan's declarations are never touched by a removal.

The pass that follows the plan edit is the negative control: at a base without a
removal read, the dropped section — which no run ever attempted, so nothing but
the removal can hold it — is filed again.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from reckon.crew import queue_edit, removals, runs
from reckon.crew.admission import queueing
from reckon.crew.dispatch_batch import queue_batch, queue_plan
from reckon.crew.dispatch_sessions import terminate
from reckon.crew.process_liveness import _process_start_time
from reckon.crew.process_signal import RUN_ID_ENV
from reckon.crew.runs import pointer_path

PROJECT = "proj"
PLAN = "plan-a"
SECTIONS = ("s1", "s2", "s3")
SERVICE = queueing.SERVICE_SESSION
COORDINATOR = "coordinator-explicit"

CONFIG = {
    "default_backend": "clive",
    "local_backend": "clive",
    "backends": {
        "clive": {
            "launch": "cli",
            "command": "codex",
            "model": "local-model",
            "effort": "medium",
            "sandbox": "worktree-full",
            "time_budget": "25m",
        }
    },
    "roles": {"implement": {}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}

#: A stand-in worker the stop ends. It carries the run's environment mark and
#: sleeps until it is signalled, so ``terminate`` sees a real process to stop.
_STAND_IN = """
import signal, sys, time

_ready = sys.argv[1]

def _end(_signum, _frame):
    raise SystemExit(0)

signal.signal(signal.SIGTERM, _end)
with open(_ready, "w", encoding="utf-8") as _handle:
    _handle.write("ready")
while True:
    time.sleep(0.05)
"""

_MARK_WAIT_SECONDS = 10.0


def _git(repository: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "--no-pager", *arguments],
        cwd=repository,
        check=True,
        capture_output=True,
    )


def _plan_html_text(slug: str, sections=SECTIONS) -> str:
    declarations = json.dumps(dict.fromkeys(sections, "implementable")).replace(
        '"', "&quot;"
    )
    body = "".join(
        f'<h2 id="{name}">Section {name}</h2>'
        f"<p>Build {name}.</p>"
        f"<p><strong>Done when</strong> the {name} check passes.</p>"
        for name in sections
    )
    return (
        "<!doctype html>\n"
        f'<meta name="docs-project" content="{PROJECT}">\n'
        '<meta name="reckon-type" content="plan">\n'
        f'<meta name="plan-slug" content="{slug}">\n'
        '<meta name="plan-status" content="active">\n'
        '<meta name="plan-version" content="3">\n'
        f'<meta name="plan-section-declarations" content="{declarations}">\n'
        f"{body}\n"
    )


def _seed_checkout(root: Path) -> Path:
    scripts = root / "skills" / "reckon-build" / "scripts"
    scripts.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1] / "skills" / "reckon-build" / "scripts"
    (scripts / "worktree_fleet.py").write_text(
        (source / "worktree_fleet.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    state = root / "docs" / "state" / PROJECT
    state.mkdir(parents=True)
    (state / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    # The project's own flight settings: the fill files for it, and the same
    # backend the queues below resolve, so the fill's fill and the explicit
    # dispatch run against one configuration.
    (state / "flight.yaml").write_text(
        json.dumps({**CONFIG, "service_queues_plans": True}) + "\n", encoding="utf-8"
    )
    plans_dir = root / "docs" / "plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    (plans_dir / f"{PLAN}.html").write_text(_plan_html_text(PLAN), encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "worker@example.invalid")
    _git(root, "config", "user.name", "Worker")
    _git(root, "add", "--", "docs", "skills")
    _git(
        root,
        "commit",
        "--no-gpg-sign",
        "-q",
        "-m",
        "chore: seed checkout",
        "-m",
        "Seed the checkout the queue pass reads.",
    )
    return root


@pytest.fixture()
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    monkeypatch.setenv("RECKON_VELOCITY_CACHE", str(config_home / "cache" / "velocity"))
    root = _seed_checkout(tmp_path / "checkout")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    queueing.forget_filled()
    return root


def _pass(queue: queueing.PlanQueue, repository: Path, *, capture=None) -> dict:
    """One service pass over the mounted project, with the project's own flight."""
    kwargs = {}
    if capture is not None:

        def store(*arguments, **keywords):
            result = queue_plan(*arguments, **keywords)
            capture.append(result)
            return result

        kwargs["queue"] = store
    return queue.fill(projects={PROJECT: repository / "docs"}, **kwargs)


def _requests() -> list[dict]:
    """The live requests, in the phases that are waiting to launch."""
    return [
        pointer
        for pointer in runs.list_live(project=PROJECT)
        if str(pointer.get("phase") or "") in ("queued", "awaiting-upstream", "held")
    ]


def _request_id(section: str) -> str:
    for pointer in _requests():
        node = pointer.get("node") or {}
        if str(node.get("section") or pointer.get("section") or "") == section:
            return str(pointer["run_id"])
    raise AssertionError(f"no request for {section!r}: {_requests()}")


def _queued_sections() -> list[str]:
    return sorted(
        str((pointer.get("node") or {}).get("section") or pointer.get("section") or "")
        for pointer in _requests()
    )


def _start_stand_in(repository: Path, *, run_id: str, tmp_path: Path):
    ready = tmp_path / f"stand-in-ready-{os.getpid()}-{os.urandom(4).hex()}"
    environment = dict(os.environ)
    environment[RUN_ID_ENV] = run_id
    child = subprocess.Popen(
        [sys.executable, "-c", _STAND_IN, str(ready)],
        cwd=str(repository),
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    # The handler is installed before the mark exists, so a stop that starts
    # after it signals a process that is ready to answer.
    deadline = time.monotonic() + _MARK_WAIT_SECONDS
    while not ready.exists() and time.monotonic() < deadline:
        if child.poll() is not None:
            break
        time.sleep(0.02)
    return child


def _reap(child) -> None:
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=10)


def _park_as_working(run_id: str, repository: Path, child) -> None:
    """Turn the queued request into a run whose process the stop can end."""
    record = dict(runs.read_pointer(run_id))
    record.update(
        {
            "phase": "working",
            "worktree": str(repository),
            "pid": child.pid,
            "pid_start_time": _process_start_time(child.pid),
            "attempt": 1,
        }
    )
    runs._write_json(pointer_path(run_id), record)


def _declarations(repository: Path) -> str:
    text = (repository / "docs" / "plans" / f"{PLAN}.html").read_text(encoding="utf-8")
    for line in text.splitlines():
        if "plan-section-declarations" in line:
            return line
    raise AssertionError("the plan names no declarations")


def _entries(sections) -> list[dict]:
    return [
        {
            "project": PROJECT,
            "plan": PLAN,
            "section": section,
            "node": f"n-{section}",
            "goal": f"build {section}",
            "time_budget": "20m",
            "spec_level": "exact",
        }
        for section in sections
    ]


def _config_for(_project: str) -> dict:
    return json.loads(json.dumps(CONFIG))


# --- the case ---------------------------------------------------------------


def test_work_taken_out_of_the_queue_stays_out(
    repository: Path, tmp_path: Path
) -> None:
    """A drop and a stop survive two passes, one after the plan was edited."""
    queue = queueing.PlanQueue()
    first = _pass(queue, repository)
    assert first["queued"] == 3, first
    assert _queued_sections() == ["s1", "s2", "s3"], _queued_sections()

    # One request is dropped before any run attempted it.
    dropped = queue_edit.drop(
        _request_id("s1"), reason="the lead took this section out of the queue"
    )
    assert dropped["removal"]["kind"] == "drop", dropped
    assert removals.removal_for(PROJECT, PLAN, "s1")["kind"] == "drop"

    # Another had begun and is stopped.
    stopped_run = _request_id("s2")
    child = _start_stand_in(repository, run_id=stopped_run, tmp_path=tmp_path)
    try:
        _park_as_working(stopped_run, repository, child)
        stopped = terminate(stopped_run)
    finally:
        _reap(child)
    assert stopped["phase"] == "stopped", stopped
    assert stopped["removal"]["kind"] == "stop", stopped
    assert removals.removal_for(PROJECT, PLAN, "s2")["kind"] == "stop"
    assert removals.removal_for(PROJECT, PLAN, "s2")["reason"] == ""

    assert _queued_sections() == ["s3"], _queued_sections()
    declarations_before = _declarations(repository)

    # The plan is edited after the removals. Without a removal record, the fill
    # reads it again and files the dropped section: a coordinator's decision is
    # undone by an unrelated edit.
    plan_path = repository / "docs" / "plans" / f"{PLAN}.html"
    plan_path.write_text(
        plan_path.read_text(encoding="utf-8").replace(
            "Build s1.", "Build s1 carefully."
        ),
        encoding="utf-8",
    )
    stat = plan_path.stat()
    os.utime(plan_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

    captured: list[dict] = []
    second = _pass(queue, repository, capture=captured)
    assert second["queued"] == 0, (second, _queued_sections())
    assert _queued_sections() == ["s3"], _queued_sections()
    assert _declarations(repository) == declarations_before

    # The removal is what holds them, rather than the absence of any run: the
    # dropped section has never had one, and the fill's own rows name the
    # removal it read.
    rows = {
        str(row.get("section")): row
        for result in captured
        for row in (result.get("results") or [])
    }
    assert rows["s1"]["removal"]["kind"] == "drop", rows.get("s1")
    assert rows["s2"]["removal"]["kind"] == "stop", rows.get("s2")
    assert "automatic fill" in rows["s1"]["reason"], rows.get("s1")

    # An explicit dispatch of each section is the coordinator's answer, and it
    # queues the work the removal had held.
    queued = queue_batch(
        _entries(("s1", "s2")),
        session=COORDINATOR,
        config_for=_config_for,
        repo_root=repository,
    )
    statuses = {
        str(row["section"]): row["status"] for row in queued.get("results") or ()
    }
    assert queued["ok"], queued
    assert statuses == {"s1": "queued", "s2": "queued"}, queued
    assert _queued_sections() == ["s1", "s2", "s3"], _queued_sections()
    assert removals.removal_for(PROJECT, PLAN, "s1") is None
    assert removals.removal_for(PROJECT, PLAN, "s2") is None
