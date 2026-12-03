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
REFUSED_HEAD = "a" * 40
# A second revision, so a case can state a refusal taken at a head the run has
# since moved past.
OTHER_HEAD = "b" * 40
OPEN_PLAN = "another-plan"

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
    *,
    session: str = SESSION,
    findings: tuple[str, ...] = ("f-one", "f-two"),
    plan_slug: str = PLAN,
    review_run: str = REVIEW_RUN,
    plan_version: int = 1,
    dispatched_at: str = "2026-11-29T10:00:00+00:00",
) -> Path:
    """Store one plan review with the named findings open.

    ``plan_version`` and ``dispatched_at`` order a review against its siblings:
    a later review of the same plan supersedes an earlier one, which is what the
    lifecycle derivation decides from these two fields.
    """
    record = {
        "project": PROJECT,
        "plan_slug": plan_slug,
        "plan_version": plan_version,
        "session": session,
        "review_run_id": review_run,
        "status": "delivered",
        "dispatched_at": dispatched_at,
        "findings": [
            {"id": finding, "text": f"{finding} needs an answer"}
            for finding in findings
        ],
        "scores": {"naming": "pass"},
    }
    return plan_review.store_plan_review(record)


def _refused_pointer(
    project: dict[str, Path],
    *,
    run_id: str = REFUSED_RUN,
    head: str = REFUSED_HEAD,
    refused_head: str | None = None,
    guard: str = "the review of the head is not stored",
    remedy: str = "record the review",
) -> None:
    """Write the live pointer a refused landing rides, naming ``head`` as its own.

    The pointer names a worktree that is not on disk, so the run's head is read
    from the record instead of a tree: the resolver treats a reclaimed worktree
    as one whose head the record supplies, and the case states it without a git
    repository. ``refused_head`` is the head the refusal was taken at, which is
    the run's own unless the case is stating a refusal the run has moved past.
    """
    runs._write_json(
        runs.pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "session": SESSION,
            "phase": "working",
            "plan": PLAN,
            "worktree": str(project["root"] / "reclaimed-worktree"),
            "head": head,
            "admission_landing": {
                "status": "refused",
                "head": refused_head or head,
                "guard": guard,
                "remedy": remedy,
            },
        },
    )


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
                "role": "implement",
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
    """A refusal reaches the stream; a landing is left to the live follower."""
    _refused_pointer(project)

    host = _host(project)
    host.adopt_live_work()
    _landed_run(project, host)
    _landed_run(project, host, run_id=EARLIER_RUN, before_watching=True)
    try:
        host.tick()
        captured = capsys.readouterr()
        log = host._log_path.read_text(encoding="utf-8")
    finally:
        host.stop("test ended")

    assert f"landing refused for run {REFUSED_RUN}" in captured.err, (
        f"the refused landing was not announced: {captured.err!r}"
    )
    assert "the review of the head is not stored" in captured.err, (
        "the refusal row must name the guard that refused"
    )
    # The refused pointer makes this pair live, so the host runs a follower and
    # leaves the landing to it, which draws the run's own row. The host records
    # the landing instead, and the pane row itself is measured by
    # ``test_a_landing_reaches_only_its_owner.py`` where no follower is live.
    assert "some-node" in log and "is promoted and landed" in log, (
        f"the landed promotion was not recorded: {log!r}"
    )
    assert EARLIER_RUN not in log, (
        "a landing from before the host began watching is not news"
    )
    assert "some-node" not in captured.out, (
        "a live follower owns the pane row; the host must not draw it too"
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


def _write_plan(project: dict[str, Path], *, status: str) -> Path:
    """Write the plan a landed review was about, at the state its work reached."""
    directory = project["docs"] / "plans"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{PLAN}.html"
    path.write_text(
        "<!doctype html><html><head>"
        f'<meta name="plan-slug" content="{PLAN}">'
        f'<meta name="plan-status" content="{status}">'
        "</head><body><main></main></body></html>",
        encoding="utf-8",
    )
    return path


def test_a_landed_plan_review_is_not_announced(
    project: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """A review whose plan has shipped is archive: nothing is owed on it.

    A second review of another plan is stored and announced, so the absence of
    a row for the landed one is a statement about the lifecycle filter rather
    than about a scan that read nothing.
    """
    _write_plan(project, status="shipped")
    _store_review()
    _store_review(plan_slug=OPEN_PLAN, review_run="r-review-open", findings=("g-one",))

    host = _host(project)
    host.adopt_live_work()
    try:
        host.tick()
        monitor = capsys.readouterr().err
    finally:
        host.stop("test ended")

    assert "g-one" in monitor, f"the live review was not announced: {monitor!r}"
    assert "f-one" not in monitor and "f-two" not in monitor, (
        f"a review whose plan has landed is not owed an answer: {monitor!r}"
    )


def test_a_superseded_review_is_not_announced(
    project: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """A review a later one of the same plan has replaced is archive too."""
    _store_review(
        findings=("old-one",),
        plan_version=1,
        dispatched_at="2026-11-29T10:00:00+00:00",
    )
    _store_review(
        findings=(),
        plan_version=2,
        review_run="r-review-2",
        dispatched_at="2026-11-29T11:00:00+00:00",
    )
    _store_review(plan_slug=OPEN_PLAN, review_run="r-review-open", findings=("g-one",))

    host = _host(project)
    host.adopt_live_work()
    try:
        host.tick()
        monitor = capsys.readouterr().err
    finally:
        host.stop("test ended")

    assert "g-one" in monitor, f"the live review was not announced: {monitor!r}"
    assert "old-one" not in monitor, (
        f"a review a later one has superseded is not owed an answer: {monitor!r}"
    )


def test_a_refusal_the_run_has_moved_past_is_not_announced(
    project: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Only a refusal at the head the run carries now is still owed.

    The same refusal stamped at the run's own head is announced beside it, so
    the silence is the head guard rather than a scan that read nothing.
    """
    _refused_pointer(project, head=OTHER_HEAD, refused_head=REFUSED_HEAD)
    _refused_pointer(
        project, run_id="r-run-refused-now", head=OTHER_HEAD, refused_head=OTHER_HEAD
    )

    host = _host(project)
    host.adopt_live_work()
    try:
        host.tick()
        monitor = capsys.readouterr().err
    finally:
        host.stop("test ended")

    assert "landing refused for run r-run-refused-now:" in monitor, (
        f"the refusal at the run's head was not announced: {monitor!r}"
    )
    assert f"landing refused for run {REFUSED_RUN}:" not in monitor, (
        f"a refusal the run has moved past is not owed an answer: {monitor!r}"
    )


def test_a_refusal_the_primary_branch_has_taken_is_not_announced(
    project: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The derivation's landed guard withdraws a refusal its branch has taken."""
    from reckon.crew import obligations

    monkeypatch.setattr(
        obligations,
        "_refused_head_is_landed",
        lambda pointer, head, *, now: True,
    )
    _refused_pointer(project)

    host = _host(project)
    host.adopt_live_work()
    try:
        host.tick()
        monitor = capsys.readouterr().err
    finally:
        host.stop("test ended")

    assert "landing refused" not in monitor, (
        f"a refusal the branch has already taken is not owed an answer: {monitor!r}"
    )


def test_landed_runs_are_read_through_the_ledgers_own_listing(
    project: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pass lists run files through the ledger's reader, not a glob of its own.

    The row is written outside the ledger's ``runs`` directory and handed to the
    pass only by the ledger's own listing, so a second reader of that layout —
    one that globbed the directory itself — would find nothing to announce.
    """
    directory = ledger.ledger_path(PROJECT).parent / "runs"
    directory.mkdir(parents=True, exist_ok=True)
    path = project["root"] / "run-store" / f"{PROMOTED_RUN}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "run_id": PROMOTED_RUN,
                "session": SESSION,
                "role": "implement",
                "node": "some-node",
                "plan": PLAN,
            }
        ),
        encoding="utf-8",
    )

    host = _host(project)
    stamp = host._watching_since + 1
    os.utime(path, (stamp, stamp))
    # Patched before the first pass: the run store answers from a cache keyed on
    # the ledger's landing directory, and a pass that read it before the patch
    # would have cached an empty answer for this directory's stamp.
    monkeypatch.setattr(ledger, "_run_files", lambda project, root=None: [path])
    try:
        host.tick()
        pane = capsys.readouterr().out
    finally:
        host.stop("test ended")

    assert "some-node" in pane and "landed" in pane, (
        f"the ledger's own run listing was not read: {pane!r}"
    )


FIGURE_GUARD = (
    "the stored figure review does not accept this head; "
    "a figure review is owed before the run lands"
)


def test_a_refusal_awaiting_its_figure_review_is_not_announced(
    project: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A figure refusal with no figure review stored waits on the reflex.

    The lander retries it once the review files, so it is not work the session
    owes: neither the monitor nor the obligations view may report it.
    """
    from reckon.crew import obligations, promotion_checks

    monkeypatch.setattr(
        promotion_checks, "_newest_figure_review", lambda project, run_id: None
    )
    _refused_pointer(project, guard=FIGURE_GUARD)

    pointer = runs.read_pointer(REFUSED_RUN)
    assert obligations.landing_refusal_awaits_a_record(pointer, FIGURE_GUARD)

    host = _host(project)
    host.adopt_live_work()
    try:
        host.tick()
        monitor = capsys.readouterr().err
    finally:
        host.stop("test ended")

    assert "landing refused" not in monitor, (
        f"a refusal waiting on its figure review is not owed work: {monitor!r}"
    )


def test_a_refusal_by_a_stored_figure_review_is_announced(
    project: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored figure review that rejects the head is a finding to repair."""
    from reckon.crew import obligations, promotion_checks

    monkeypatch.setattr(
        promotion_checks,
        "_newest_figure_review",
        lambda project, run_id: {"run_id": run_id, "rubric": "figure"},
    )
    _refused_pointer(project, guard=FIGURE_GUARD)

    pointer = runs.read_pointer(REFUSED_RUN)
    assert not obligations.landing_refusal_awaits_a_record(pointer, FIGURE_GUARD)

    host = _host(project)
    host.adopt_live_work()
    try:
        host.tick()
        monitor = capsys.readouterr().err
    finally:
        host.stop("test ended")

    assert f"landing refused for run {REFUSED_RUN}" in monitor, (
        f"a rejecting figure review is owed a repair: {monitor!r}"
    )
