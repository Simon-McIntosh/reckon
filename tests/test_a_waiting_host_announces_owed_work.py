"""A session host announces the work its session owes, even while it waits.

On 29 November a session's host sat alive for eight hours holding no follower
after the session's two plan reviews reached ``delivered``. Its census read
``waiting_for_dispatch: true``, both reviews were stored 45 minutes later with
findings nobody had answered, and nothing told the session; it learned only
when the lead asked what was wrong.

The host is the session's one reader between dispatches, so it announces every
event the session owns that changes what it must do: a stored plan review with
unanswered findings, a run a promotion has landed, and a landing the
automatic pass refused. Each is one row on the host's stream naming the event
and the action it asks for, written even when the host holds no follower, and
written once. A pair that owns such an event is owed a follower, so the host
holds one.

The negative control is the base revision itself: the cases here run against a
waiting host there and the stored review is announced by nothing.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from reckon import ledger
from reckon.crew import plan_review, runs, session_host

REPO_ROOT = Path(__file__).resolve().parents[1]

PROJECT = "proj"
SESSION = "session-owner"
OTHER_SESSION = "session-other"
PLAN = "a-plan"
REVIEW_RUN = "r-review-1"
PROMOTED_RUN = "r-run-landed"
EARLIER_RUN = "r-run-landed-before-watching"
REFUSED_RUN = "r-run-refused"

POLL_SECONDS = "0.2"

# Each start of the stub follower appends the argv it was handed and holds the
# pane open, so a case reads which pair the host started rather than inferring
# it from a pid.
FAKE_FOLLOWER = (
    "import os, sys, time\n"
    "with open(os.environ['FOLLOWER_RECORD'], 'a', encoding='utf-8') as handle:\n"
    "    handle.write(' '.join(sys.argv[1:]) + '\\n')\n"
    "while True:\n"
    "    time.sleep(0.1)\n"
)


def _store_review(
    *, session: str = SESSION, findings: tuple[str, ...] = ("f-one", "f-two")
) -> Path:
    """Store one plan review of this session's with the named findings open."""
    record = {
        "project": PROJECT,
        "plan_slug": PLAN,
        "plan_version": 1,
        "session": session,
        "review_run_id": REVIEW_RUN,
        "status": "delivered",
        "findings": [
            {"id": finding, "text": f"{finding} needs an answer"}
            for finding in findings
        ],
        "scores": {"naming": "pass"},
    }
    return plan_review.store_plan_review(record)


def _landed_run(
    project: dict[str, Path],
    host: session_host.SessionHost,
    *,
    run_id: str = PROMOTED_RUN,
    session: str = SESSION,
    before_watching: bool = False,
) -> Path:
    """Write the durable row a promotion leaves for a run of this session.

    The row is stamped after the moment the host began watching, which is what
    makes it a landing that arrives while the host is up. ``before_watching``
    stamps it before that moment instead, which is history the session already
    knows about and must not be told again.
    """
    directory = ledger.ledger_path(PROJECT).parent / "runs"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{run_id}.json"
    path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "session": session,
                "node": "some-node",
                "plan": PLAN,
            }
        ),
        encoding="utf-8",
    )
    stamp = host._watching_since + (-10 if before_watching else 1)
    os.utime(path, (stamp, stamp))
    return path


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """A temporary crew home, a mounted project, and this process as the owner.

    The review store and the ledger both resolve through the configuration
    home, so ``RECKON_HOME`` moves them under the temporary tree. The mounted
    project is what the host scans for a review stored after its run ended, so
    the registry names this tree and no other.
    """
    home = tmp_path / "home"
    home.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()
    mounts = tmp_path / "mounts.json"
    mounts.write_text(json.dumps({"mounts": {PROJECT: str(docs)}}), encoding="utf-8")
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
    """A host for this process's owner pair, told the fleet holds no live run.

    The live-work seam is how a harness states the fleet; answering ``None`` is
    the waiting host the incident describes. The owed-work scan is not stubbed:
    it reads the review store and the ledger the cases write.
    """
    return session_host.SessionHost(
        owner={
            "pid": os.getpid(),
            "start_time": session_host.process_start_time(os.getpid()),
        },
        follower_argv=[sys.executable, "-c", FAKE_FOLLOWER],
        environ=_environ(project),
        live_view=lambda project_name, session: None,
    )


def _wait_for(predicate, *, timeout: float = 20.0, description: str) -> None:
    """Wait until the predicate holds, or fail naming what was awaited."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    pytest.fail(f"timed out after {timeout:g}s waiting for {description}")


def _follower_lines(project: dict[str, Path]) -> list[str]:
    path = project["followers"]
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_a_waiting_host_announces_a_stored_reviews_unanswered_findings(
    project: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """With no live run, the stored review reaches the host's stream in one row.

    A review of another session is stored beside it so the absence of a row for
    that one is a statement about the session filter rather than about an
    instrument that read nothing.
    """
    _store_review(session=OTHER_SESSION, findings=("g-one",))
    _store_review()

    host = _host(project)
    assert host._waiting_for_dispatch is True, "the host must start with no live run"
    host.adopt_live_work()
    try:
        host.tick()
        monitor = capsys.readouterr().err
        child = host._children[(PROJECT, SESSION)]
        follower_pid = child.pid
        _wait_for(
            lambda: _follower_lines(project),
            description="the follower to record its argv",
        )
    finally:
        host.stop("test ended")

    assert "plan review r-review-1 of a-plan owes 2 unanswered findings" in monitor, (
        f"the waiting host announced nothing for the stored review: {monitor!r}"
    )
    assert "f-one" in monitor and "f-two" in monitor, (
        "the row must name the unanswered findings, not only their count"
    )
    assert "g-one" not in monitor, (
        "another session's review is not this session's to announce"
    )

    assert follower_pid is not None, (
        "a session owning a stored review owes a live follower"
    )
    assert any(
        f"--project {PROJECT}" in line and f"--session {SESSION}" in line
        for line in _follower_lines(project)
    ), f"no follower was started for the pair: {_follower_lines(project)!r}"


def test_a_promoted_run_and_a_refused_landing_are_announced(
    project: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """A landing the ledger records, and a refusal on a live pointer, each land a row."""
    runs._write_json(
        runs.pointer_path(REFUSED_RUN),
        {
            "run_id": REFUSED_RUN,
            "project": PROJECT,
            "session": SESSION,
            "phase": "working",
            "plan": PLAN,
            "admission_landing": {
                "status": "refused",
                "head": "a" * 40,
                "guard": "the review of the head is not stored",
                "remedy": "record the review",
            },
        },
    )

    host = _host(project)
    host.adopt_live_work()
    _landed_run(project, host)
    _landed_run(project, host, run_id=EARLIER_RUN, before_watching=True)
    try:
        host.tick()
        monitor = capsys.readouterr().err
    finally:
        host.stop("test ended")

    assert f"run {PROMOTED_RUN} for some-node is promoted and landed" in monitor, (
        f"the landed promotion was not announced: {monitor!r}"
    )
    assert f"landing refused for run {REFUSED_RUN}" in monitor, (
        f"the refused landing was not announced: {monitor!r}"
    )
    assert "the review of the head is not stored" in monitor, (
        "the refusal row must name the guard that refused"
    )
    assert EARLIER_RUN not in monitor, (
        "a landing from before the host began watching is not news"
    )


def test_an_event_is_announced_once(
    project: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """A second tick over the same stores writes nothing new to the stream."""
    _store_review()

    host = _host(project)
    host.adopt_live_work()
    try:
        host.tick()
        first = capsys.readouterr().err
        host.tick()
        second = capsys.readouterr().err
    finally:
        host.stop("test ended")

    assert "owes 2 unanswered findings" in first, f"nothing announced: {first!r}"
    assert second.count("owes 2 unanswered findings") == 0, (
        f"the same review was announced twice: {second!r}"
    )
