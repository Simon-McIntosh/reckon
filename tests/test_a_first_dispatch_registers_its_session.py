"""A session's first dispatch registers the follower its host starts.

A Claude Code session with the crew-host plugin linked runs one session host on
a node-local FIFO. The host starts ``crew follow`` and publishes the child's pid
in its census the moment it spawns it, but the follower registers itself a
moment later, once its interpreter has started. A dispatch that reads only the
census therefore meets a pair with no registration and refuses it for want of a
registered follower -- on the very first dispatch of every hosted session, which
is exactly the dispatch the host was asked to serve.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from reckon import crew
from reckon.crew import follower_registration, session_host

# The suite suppresses watcher arming by default; these cases decide on the
# harness, so they run with arming allowed and register their own watcher
# process rather than starting a producer.
pytestmark = pytest.mark.arms_watch_producer

# The session this process reads as. A request reaches only this process's own
# host FIFO and is written only for the pair that process is, so a case that
# expects the host to be asked must name the session the environment declares.
CLAUDE_SESSION = "claude-session-host-test"

PROJECT = "sample"

CONFIG = {
    "default_backend": "alpha",
    "backends": {
        "alpha": {
            "launch": "cli",
            "command": "codex",
            "model": "some-model",
            "effort": "high",
            "sandbox": "worktree-full",
            "session_reuse": True,
            "time_budget": "25m",
        }
    },
    "roles": {"implement": {}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}


@pytest.fixture()
def isolated_project(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """A mountable repository plus a configuration home, as dispatch needs."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    repo = tmp_path / "repo"
    scripts = repo / "skills" / "reckon-build" / "scripts"
    scripts.mkdir(parents=True)
    plans = repo / "docs" / "plans"
    plans.mkdir(parents=True)
    fleet_script = (
        Path(__file__).parents[1]
        / "skills"
        / "reckon-build"
        / "scripts"
        / "worktree_fleet.py"
    )
    (scripts / "worktree_fleet.py").write_text(
        fleet_script.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (plans / "fixture.html").write_text(
        (
            "<!doctype html>\n<html><head>\n"
            '<meta name="docs-project" content="sample">\n'
            '<meta name="reckon-type" content="plan">\n'
            '<meta name="plan-slug" content="fixture">\n'
            '</head><body><h2 id="guard">Dispatch guard</h2></body></html>\n'
        ),
        encoding="utf-8",
    )
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    for arguments in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "worker@example.invalid"],
        ["config", "user.name", "Worker"],
        ["add", "seed.txt", "skills", "docs/plans/fixture.html"],
        ["commit", "-q", "-m", "chore: seed"],
    ):
        subprocess.run(
            ["git", *arguments],
            cwd=repo,
            encoding="utf-8",
            check=True,
            capture_output=True,
        )
    (config_home / "mounts.json").write_text(
        json.dumps({"sample": str(repo / "docs")}), encoding="utf-8"
    )
    return config_home, repo


def _node(config_home: Path, name: str) -> crew.TaskNode:
    return crew.TaskNode(
        id=f"node-{name}",
        goal="record dispatch admission for the calling session's host",
        plan="fixture",
        section="guard",
        spec_level="exact",
        done_when="pytest reports one passing session-host dispatch case",
        write_paths=[f"src/{name}.py"],
        time_budget="20m",
        manifest_path=str(config_home / "manifests" / f"{name}.md"),
    )


def _spawn_runner() -> subprocess.Popen[str]:
    """A long-lived process used as a genuinely running registered watcher."""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _register_watcher(project: str, pid: int) -> None:
    """Register a running process as the project's watcher seat."""
    path = crew.watch_lock_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        crew._write_watch_record(
            handle,
            {"pid": pid, "pid_start_time": crew._process_start_time(pid)},
        )


def _claude_env(monkeypatch, runtime: Path) -> None:
    """Make this process read as the calling Claude session with a runtime dir.

    The host's census record directory is moved beside the runtime dir, so a
    case never reads or writes the real config home and both the writer here and
    the reader under test resolve the same temp tree.
    """
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("RECKON_SESSION_HOST_STATE_DIR", str(runtime / "session-hosts"))
    monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", CLAUDE_SESSION)
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)


def _session_host_fifo(runtime: Path) -> Path:
    """The FIFO path a session host owns for this test's Claude process."""
    pid = os.getpid()
    start = crew._process_start_time(pid)
    assert start, "the running node id must have a kernel start tick"
    return runtime / "reckon-session-host" / f"{pid}-{start}.fifo"


def _write_host_record(children: list[dict]) -> Path:
    """Write the calling session's host census into the host module's state dir.

    The directory and the filename suffix are the ones the host itself resolves,
    so this fixture writes where the reader under test looks rather than at a
    second hardcoded spelling of the same path.
    """
    pid = os.getpid()
    start = crew._process_start_time(pid)
    assert start, "the running node id must have a kernel start tick"
    directory = session_host._state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{pid}-{start}{session_host.RECORD_SUFFIX}"
    path.write_text(json.dumps({"pid": pid, "children": children}), encoding="utf-8")
    return path


class _FirstDispatchHost:
    """A host that behaves as the real one does on a first request.

    It spawns the follower and publishes its pid in the census at once. A real
    follower registers itself only after its interpreter has started, which is
    the gap a first dispatch meets on a session that has never been followed.
    """

    def __init__(self, fifo: Path, project: str, session: str, spawn=None) -> None:
        self.fifo = fifo
        self.project = project
        self.session = session
        self.spawn = spawn or _spawn_follower
        self.child: subprocess.Popen | None = None
        self.opened = threading.Event()
        self.stop_requested = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        assert self.opened.wait(5), "the stub host never opened its FIFO"

    def stop(self) -> None:
        self.stop_requested.set()
        self._thread.join(timeout=5)
        if self.child is not None and self.child.poll() is None:
            self.child.terminate()
            self.child.wait(timeout=5)

    def _run(self) -> None:
        handle = os.open(self.fifo, os.O_RDWR)
        self.opened.set()
        try:
            data = b""
            while b"\n" not in data:
                chunk = os.read(handle, 4096)
                if not chunk:
                    return
                data += chunk
            self.line = data.split(b"\n", 1)[0]
            self.child = self.spawn(self.project, self.session)
            _write_host_record(
                [
                    {
                        "project": self.project,
                        "session": self.session,
                        "pid": self.child.pid,
                    }
                ]
            )
            self.stop_requested.wait(60)
        finally:
            os.close(handle)


def _spawn_follower(project: str, session: str) -> subprocess.Popen:
    """A real waiting follower: it registers itself, as ``crew follow`` does."""
    script = (
        "import sys, time\n"
        "from reckon.crew import runs\n"
        "registration = runs.follower_registration(\n"
        "    sys.argv[1], sys.argv[2], delivery='stream'\n"
        ")\n"
        "registration.__enter__()\n"
        "time.sleep(60)\n"
    )
    root = Path(__file__).parents[1]
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(root)
    return subprocess.Popen(
        [sys.executable, "-c", script, project, session],
        cwd=str(root),
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _spawn_census_only_child(project: str, session: str) -> subprocess.Popen:
    """A child a host could start and lose before it registers anything."""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _dispatch(config_home: Path, repo: Path, session: str):
    return crew.dispatch(
        node=_node(config_home, session),
        project="sample",
        repo=repo,
        config=CONFIG,
        session=session,
        launcher=lambda *args, **kwargs: 4242,
        watch_required=True,
    )


def test_a_first_dispatch_from_a_hosted_session_is_accepted(
    isolated_project: tuple[Path, Path], tmp_path: Path, monkeypatch
) -> None:
    config_home, repo = isolated_project
    session = CLAUDE_SESSION
    runtime = tmp_path / "run-runtime"
    runtime.mkdir()
    _claude_env(monkeypatch, runtime)
    fifo = _session_host_fifo(runtime)
    fifo.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(fifo)
    host = _FirstDispatchHost(fifo, PROJECT, session)
    runner = _spawn_runner()
    try:
        _register_watcher(PROJECT, runner.pid)
        assert (
            follower_registration.follower_state(PROJECT, session)["registered"]
            is False
        )
        host.start()
        record = _dispatch(config_home, repo, session)
        state = follower_registration.follower_state(PROJECT, session)
        child_pid = host.child.pid
    finally:
        host.stop()
        runner.terminate()
        runner.wait(timeout=5)

    assert host.line is not None, "the request must reach the host's FIFO"
    assert record["watch"]["session_attached"] is True
    assert record["watch"]["delivery"] == "host"
    assert record["watch"]["arming_line"] == ""
    assert state["live"] is True, state["not_live_because"]
    assert state["follower"].get("pid") == child_pid


def test_a_first_dispatch_without_a_session_host_is_still_refused(
    isolated_project: tuple[Path, Path], tmp_path: Path, monkeypatch
) -> None:
    config_home, repo = isolated_project
    session = "session-unhosted"
    runtime = tmp_path / "run-runtime"
    runtime.mkdir()
    _claude_env(monkeypatch, runtime)
    runner = _spawn_runner()
    try:
        _register_watcher(PROJECT, runner.pid)
        with pytest.raises(crew.WatcherRequired) as refusal:
            _dispatch(config_home, repo, session)
    finally:
        runner.terminate()
        runner.wait(timeout=5)

    text = str(refusal.value)
    assert "has no registered follower" in text
    assert "reckon crew follow" in text, "the existing remedy is named"


def test_a_census_child_that_never_registers_is_still_refused(
    isolated_project: tuple[Path, Path], tmp_path: Path, monkeypatch
) -> None:
    """The census alone is not a follower: with no registration the guard fires."""
    from reckon.crew import dispatch_watch as dispatch_watch_module

    # The wait is bounded by the producer deadline; shortening it measures the
    # predicate rather than spending half a minute on a follower that never came.
    monkeypatch.setattr(
        dispatch_watch_module, "WATCHER_LOAD_BOUND_SECONDS", 0.6, raising=False
    )
    config_home, repo = isolated_project
    session = "session-lost-follower"
    runtime = tmp_path / "run-runtime"
    runtime.mkdir()
    _claude_env(monkeypatch, runtime)
    fifo = _session_host_fifo(runtime)
    fifo.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(fifo)
    host = _FirstDispatchHost(fifo, PROJECT, session, spawn=_spawn_census_only_child)
    runner = _spawn_runner()
    try:
        _register_watcher(PROJECT, runner.pid)
        host.start()
        with pytest.raises(crew.WatcherRequired) as refusal:
            _dispatch(config_home, repo, session)
    finally:
        host.stop()
        runner.terminate()
        runner.wait(timeout=5)

    assert "has no registered follower" in str(refusal.value)
