"""A landing reaches the pane only for the run its session dispatched.

A session host announces a landed run of its session between dispatches. A
plan review is promoted under the session that asked for the review, so a
sentence drawn for every promoted run tells a session about work it neither
dispatched nor had to act on: three such lines were read on one pane on
1 December, each for a plan review.

A landing is not a sentence beside a run; it is that run's row reaching its
last word. So the host draws it on the pane, in the pane's own columns, and
only for a run the session dispatched for implementation. A review's promotion
reaches the pane only through the run it reviewed, which the follower draws.

The negative control is the base revision itself: there the same poll writes
two ``is promoted and landed`` sentences to the error stream and nothing to
the pane.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from reckon import ledger
from reckon.crew import runs, session_host

REPO_ROOT = Path(__file__).resolve().parents[1]

PROJECT = "proj"
SESSION = "session-owner"
PLAN = "a-plan"
IMPLEMENT_RUN = "r-implement-landed"
REVIEW_RUN = "r-plan-review-landed"

POLL_SECONDS = "0.2"

# Each start of the stub follower appends the argv it was handed and holds the
# pane open, so a case reads which pair the host started rather than inferring
# it from a pid. It writes nothing to the pane: the row this file measures is
# the host's own.
FAKE_FOLLOWER = (
    "import os, sys, time\n"
    "with open(os.environ['FOLLOWER_RECORD'], 'a', encoding='utf-8') as handle:\n"
    "    handle.write(' '.join(sys.argv[1:]) + '\\n')\n"
    "while True:\n"
    "    time.sleep(0.1)\n"
)


def _landed_row(
    host: session_host.SessionHost,
    *,
    run_id: str,
    role: str,
    node: str,
) -> Path:
    """Write the durable row a promotion leaves for one run of this session.

    The row is stamped after the moment the host began watching, which is what
    makes it a landing that arrives while the host is up.
    """
    directory = ledger.ledger_path(PROJECT).parent / "runs"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{run_id}.json"
    path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "session": SESSION,
                "role": role,
                "node": node,
                "plan": PLAN,
            }
        ),
        encoding="utf-8",
    )
    stamp = host._watching_since + 1
    os.utime(path, (stamp, stamp))
    return path


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """A temporary crew home, a mounted project, and this process as the owner.

    The ledger resolves through the configuration home, so ``RECKON_HOME``
    moves it under the temporary tree. The mounted project is what the host
    scans, so the registry names this tree and no other.
    """
    home = tmp_path / "home"
    home.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()
    mounts = tmp_path / "mounts.json"
    mounts.write_text(json.dumps({PROJECT: str(docs)}), encoding="utf-8")
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(mounts))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION)
    monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
    assert runs.crew_home().is_relative_to(tmp_path)
    return {
        "home": home,
        "docs": docs,
        "root": tmp_path,
        "followers": tmp_path / "followers.log",
    }


def _environ(project: dict[str, Path]) -> dict[str, str]:
    environ = dict(os.environ)
    environ["PYTHONPATH"] = str(REPO_ROOT)
    environ["RECKON_HOME"] = str(project["home"])
    environ["RECKON_MOUNTS_PATH"] = str(project["root"] / "mounts.json")
    environ["RECKON_SESSION_HOST_STATE_DIR"] = str(project["root"] / "state")
    environ["RECKON_SESSION_HOST_LOG_DIR"] = str(project["root"] / "logs")
    environ["RECKON_SESSION_HOST_POLL_SECONDS"] = POLL_SECONDS
    environ["FOLLOWER_RECORD"] = str(project["followers"])
    environ["CLAUDE_CODE_SESSION_ID"] = SESSION
    environ["CLAUDE_PID"] = str(os.getpid())
    return environ


def _host(project: dict[str, Path]) -> session_host.SessionHost:
    """A host for this process's owner pair, told the fleet holds no live run."""
    return session_host.SessionHost(
        owner={
            "pid": os.getpid(),
            "start_time": session_host.process_start_time(os.getpid()),
        },
        follower_argv=[sys.executable, "-c", FAKE_FOLLOWER],
        environ=_environ(project),
        live_view=lambda project_name, session: None,
    )


def _follower_lines(project: dict[str, Path]) -> list[str]:
    path = project["followers"]
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def _wait_for(predicate, *, timeout: float = 20.0, description: str) -> None:
    """Wait until the predicate holds, or fail naming what was awaited."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    pytest.fail(f"timed out after {timeout:g}s waiting for {description}")


def _landing_lines(text: str, node: str) -> list[str]:
    """The pane's lines that are a landing row for the run named ``node``.

    A pane row names its run's node rather than the run id, which is the pane's
    own convention and why the row's identity is read from the node here.
    """
    return [line for line in text.splitlines() if node in line and "landed" in line]


def test_only_the_implement_runs_landing_reaches_the_pane(
    project: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """One promoted implement run and one promoted plan review: one row, no error line.

    Both rows are recorded under this session and both land after the host
    began watching, so the review's silence is the owner rule rather than a
    row the scan never reached.
    """
    host = _host(project)
    host.adopt_live_work()
    _landed_row(host, run_id=IMPLEMENT_RUN, role="implement", node="some-node")
    _landed_row(host, run_id=REVIEW_RUN, role="review", node="plan-review-some-plan")
    try:
        host.tick()
        captured = capsys.readouterr()
        _wait_for(
            lambda: _follower_lines(project),
            description="the follower to record its argv",
        )
    finally:
        host.stop("test ended")

    pane = captured.out
    stream = captured.err

    # Read first, so a base revision that writes its landings here names them in
    # this failure rather than only reading as an empty pane.
    assert "is promoted and landed" not in stream, (
        f"a landing belongs on the pane, not the error stream: {stream!r}"
    )

    implement_lines = _landing_lines(pane, "some-node")
    assert len(implement_lines) == 1, (
        f"the implement run's landing is not exactly one pane row: {pane!r}"
    )
    assert not implement_lines[0].lstrip().startswith("[crew]"), (
        f"a landing must be a run row, not a sentence: {implement_lines[0]!r}"
    )
    assert "implement" in implement_lines[0], (
        f"the row must carry the run's role: {implement_lines[0]!r}"
    )

    assert "plan-review-some-plan" not in pane, (
        f"a review's promotion adds no row of its own to the pane: {pane!r}"
    )
    assert "is promoted and landed" not in stream, (
        f"a landing belongs on the pane, not the error stream: {stream!r}"
    )
    assert "landed" not in stream, f"no landing reaches the error stream: {stream!r}"

    assert any(
        f"--project {PROJECT}" in line and f"--session {SESSION}" in line
        for line in _follower_lines(project)
    ), "a pair owning a landing is owed a follower"
