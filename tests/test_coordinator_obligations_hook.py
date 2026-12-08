"""The obligations hook speaks only for a session that is coordinating.

Every case here drives the hook as the harness does: a subprocess, hook JSON on
stdin, and the synthesised config home the payload's working directory resolves
through.  The two mapping rules are exercised separately, because a session
named verbatim after its crew session and a session whose follower was armed by
its own process resolve through different evidence -- and the second rule's
negative direction is what keeps one coordinator's list off another's screen.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import sysconfig
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import obligation_snapshot, recovery, runs
from reckon.crew.obligations import obligations as obligations_view
from reckon.hooks.coordinator_obligations import (
    digest_path,
    duty_digest,
    format_checklist,
)
from tests.helpers.git import git as _git
from tests.real_home_traces import traces_naming

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK = REPO_ROOT / "reckon" / "hooks" / "coordinator_obligations.py"
AUTHORITY_LINE = "mirror these into your task list; reckon's list is the authority"
PROJECT = "hook-fixture"
SESSION = "coordinator-hook-fixture"
RUN_ID = "run-hook-fixture"
NODE_ID = "hook-fixture-node"
FIRST_RUN_ID = "run-hook-alpha"
FIRST_NODE_ID = "hook-alpha-node"
SECOND_RUN_ID = "run-hook-beta"
SECOND_NODE_ID = "hook-beta-node"
SCORING_RUN_ID = "run-hook-scoring"
SCORING_NODE_ID = "hook-scoring-node"
# The lane a run arrived on, and the lane this fixture's host declares as the
# local default. A composed review dispatch names the first; the injected
# command must name neither, leaving the picker to choose.
FOREIGN_BACKEND = "codex"
LOCAL_BACKEND = "clive"
HELD_ITEMS = 25
# Held trees are staged with distinct retention ages, the first and oldest at
# HELD_OLDEST_AGE seconds and each later tree HELD_AGE_STEP seconds newer, so
# the collapsed line's oldest figure is one value the test can name.
HELD_OLDEST_AGE = 2_940
HELD_AGE_STEP = 60

# An age the hook renders from wall-clock distances, such as "2s" or "1h3m".
AGE = re.compile(r"\d+d\d+h|\d+h\d+m|\d+m\d+s|\d+s")

# A pid no process can hold, so a case that registers no follower still names a
# harness identity rather than letting the runner's CLAUDE_PID or the hook's
# ancestry walk reach into the drive.
_ABSENT_HARNESS_PID = 2_147_483_647


def _stamp(path: Path) -> tuple[int, int] | None:
    """A file's identity for an untouched check, or None when it is absent."""
    try:
        metadata = path.stat()
    except OSError:
        return None
    return (metadata.st_mtime_ns, metadata.st_size)


@pytest.fixture()
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(home / "mounts.json"))
    return home


@pytest.fixture()
def repository(tmp_path: Path, config_home: Path) -> Path:
    root = tmp_path / "repo"
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
        ("add", "seed.txt"),
        ("commit", "-q", "-m", "test: seed hook fixture"),
    ):
        _git(root, *arguments)
    # A run's tier is read from the diff of the commit it cites against that
    # commit's own parent, so a cited root commit measures no path at all. The
    # runtime source lands in a second commit, which is what a run that owes a
    # review cites.
    (root / "reckon").mkdir()
    (root / "reckon" / "fixture_runtime.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(root, "add", "reckon/fixture_runtime.py")
    _git(root, "commit", "-q", "-m", "test: seed a runtime source")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _live_run(
    repository: Path,
    tmp_path: Path,
    *,
    run_id: str,
    node_id: str,
    status: str,
    role: str,
) -> Path:
    """Record one live run whose manifest reports ``status`` under its own role."""
    manifest = tmp_path / "manifests" / f"{run_id}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(f"node: {node_id}\nstatus: {status}\n", encoding="utf-8")
    runs._write_json(
        runs.pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "session": SESSION,
            "repo": str(repository),
            "worktree": str(repository),
            "base_sha": _git(repository, "rev-parse", "HEAD"),
            "process_alive": False,
            "role": role,
            "manifest_path": str(manifest),
            "node": {
                "id": node_id,
                "plan": "fixture-plan",
                "section": "fixture-section",
                "time_budget": "20m",
                "write_paths": ["seed.txt"],
            },
        },
    )
    return manifest


def _publish_snapshot() -> None:
    """Publish the fixture's derived obligations as a fresh snapshot.

    The prompt path reads what the project's producer published, so a case that
    drives it publishes first: the snapshot carries the payload the hook used to
    derive, written with the module's own writer into the case's temporary
    configuration home, ages stored as the instant they are measured from. The
    producer is this process, which is alive for the drive, and the stamp is the
    one computed for this checkout's source -- the same file the hook loads its
    reader from -- so the drive reads it as fresh for the same reasons a real
    producer's snapshot would be.
    """
    computed_at = datetime.now(tz=UTC)
    document = obligation_snapshot.document_for(
        obligations_view(PROJECT, SESSION),
        computed_at=computed_at,
        stream_offset=0,
        producer={
            "pid": os.getpid(),
            "pid_start_time": obligation_snapshot.process_start_time(os.getpid()),
            "started_at": computed_at.isoformat(),
            "code_stamp": obligation_snapshot.source_code_stamp(),
        },
    )
    obligation_snapshot.write_snapshot(PROJECT, SESSION, document)


def _blocked_run(
    repository: Path,
    tmp_path: Path,
    *,
    run_id: str = RUN_ID,
    node_id: str = NODE_ID,
) -> Path:
    """Record one live run whose manifest holds its own turn open."""
    return _live_run(
        repository,
        tmp_path,
        run_id=run_id,
        node_id=node_id,
        status="blocked",
        role="implement",
    )


def _review_ready_run(
    repository: Path,
    tmp_path: Path,
    *,
    run_id: str,
    node_id: str,
) -> Path:
    """Record one ended review run that filed no record, so its duty stands.

    A review run's deliverable is the review it wrote, so a complete manifest
    under the review role is promotable rather than scoring. The duty is shown
    for the run's own delivery refusal, not for the run's completion: a review
    whose supervisor has recorded no exit is still producing its record, and a
    delivery still coming is left to the automatic promoter and listed nowhere.
    The supervisor's exit receipt is therefore staged with the run, which makes
    it ended -- and, with no stored record behind it, refused -- so the duty the
    coordinator reads is the one this case is about.
    """
    manifest = _live_run(
        repository,
        tmp_path,
        run_id=run_id,
        node_id=node_id,
        status="complete",
        role="review",
    )
    directory = runs.run_dir(run_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "exit.json").write_text(
        json.dumps({"run_id": run_id, "exit_code": 0}), encoding="utf-8"
    )
    return manifest


def _scoring_run(
    repository: Path,
    tmp_path: Path,
    *,
    run_id: str,
    node_id: str,
    backend: str,
) -> Path:
    """Record one completed run whose head no review has read yet.

    The manifest names the head commit, which is what makes the run scoring
    rather than promotable: completion with no review of that revision. The
    recorded backend is the lane the run was carried on, and the composed
    review dispatch for it names that lane.
    """
    manifest = tmp_path / "manifests" / f"{run_id}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    head = _git(repository, "rev-parse", "HEAD")
    manifest.write_text(
        f"node: {node_id}\nstatus: complete\ncommits: [{head}]\n", encoding="utf-8"
    )
    runs._write_json(
        runs.pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "session": SESSION,
            "repo": str(repository),
            "worktree": str(repository),
            "base_sha": head,
            "process_alive": False,
            "role": "implement",
            "backend": backend,
            "manifest_path": str(manifest),
            "node": {
                "id": node_id,
                "plan": "fixture-plan",
                "section": "fixture-section",
                "time_budget": "20m",
                "write_paths": ["seed.txt"],
            },
        },
    )
    return manifest


@pytest.fixture()
def local_lane_config(config_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A host flight config declaring a local lane beside a metered backend.

    The hook reads the local lane default from the resolved flight config, so
    the fixture plants the host layer of the synthetic home -- never the
    operator's own file -- and names it through the environment override, so an
    operator variable cannot reach into the case.
    """
    path = config_home / "flight.yaml"
    path.write_text(
        "\n".join(
            [
                "version: 1",
                f"default_backend: {LOCAL_BACKEND}",
                f"local_backend: {LOCAL_BACKEND}",
                "backends:",
                f"  {LOCAL_BACKEND}:",
                "    launch: in-harness",
                "    sandbox: worktree-full",
                "    session_reuse: false",
                f"  {FOREIGN_BACKEND}:",
                "    launch: cli",
                f"    command: {FOREIGN_BACKEND}",
                "    model: fixture-model",
                "    sandbox: worktree-full",
                "    session_reuse: false",
                "",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("RECKON_FLIGHT_CONFIG", str(path))
    return path


def _retained_worktrees(repository: Path, tmp_path: Path, count: int) -> None:
    """Promote runs whose retained worktrees are still registered.

    Every row names its own tree and its own retention instant, so the derived
    items are distinct runs while the remedy each row carries is a sweep
    confined to that row's own run. Each tree is left holding a commit its
    primary branch does not reach, because that is the question the duty view
    asks of a retained tree: a clean tree whose head main already reaches holds
    nothing a collection would lose, so it is not a duty at all.
    """
    now = datetime.now(tz=UTC)
    trees = tmp_path / "managed-worktrees" / SESSION
    trees.mkdir(parents=True)
    rows: list[dict[str, object]] = []
    for index in range(count):
        node_id = f"held-node-{index:02d}"
        tree = trees / node_id
        _git(repository, "worktree", "add", "-q", "--detach", str(tree), "HEAD")
        (tree / f"held-node-{index:02d}.txt").write_text("work\n", encoding="utf-8")
        _git(tree, "add", f"held-node-{index:02d}.txt")
        _git(tree, "commit", "-q", "-m", f"test: leave work in {node_id}")
        retained_at = (
            now - timedelta(seconds=HELD_OLDEST_AGE - index * HELD_AGE_STEP)
        ).isoformat()
        rows.append(
            {
                "run_id": f"held-run-{index:02d}",
                "plan": "fixture-plan",
                "node": node_id,
                "completed_at": retained_at,
                "worktree_retention": {
                    "worktree": str(tree),
                    "retained_at": retained_at,
                },
            }
        )
    ledger = repository / "docs" / "state" / PROJECT / "crew.json"
    ledger.write_text(
        json.dumps(
            {
                "updated": now.isoformat(),
                "project": PROJECT,
                "doc": "crew",
                "data": {"members": [], "runs": rows, "holds": [], "_version": 1},
            }
        ),
        encoding="utf-8",
    )


def _hook(
    mode: str,
    payload: dict[str, object],
    *,
    claude_pid: int | None = None,
    publish: bool = True,
) -> subprocess.CompletedProcess[str]:
    # Both paths read the session's published snapshot, so a drive publishes the
    # current state first, exactly as the project's producer republishes on a
    # trigger before the next event. The stop path also derives inline, but only
    # when the snapshot is not fresh, which these drives never leave it. A case
    # that changes the live pointers and then drives the hook with ``publish``
    # off is modelling the real gap the hook closes: an acknowledgement or its
    # lapse is recorded on the run without republishing the session's snapshot,
    # so the list the hook reads is the one computed before the change.
    if publish:
        _publish_snapshot()
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(REPO_ROOT)
    # Every case names its harness identity, so nothing ambient steers the
    # drive: the subprocess is told the pid the fixture registered as its owner
    # rather than inheriting CLAUDE_PID from whichever runner started the test
    # or falling back to the hook's ancestry walk, which under a real harness
    # finds the real harness instead of the fixture's session.
    environment["CLAUDE_PID"] = str(
        claude_pid if claude_pid is not None else _pinned_harness_pid()
    )
    return subprocess.run(
        [sys.executable, str(HOOK), "--hook", mode],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )


def _prompt_payload(directory: Path, session_id: str) -> dict[str, object]:
    return {
        "session_id": session_id,
        "cwd": str(directory),
        "hook_event_name": "UserPromptSubmit",
    }


def _stop_payload(
    directory: Path, session_id: str, **extra: object
) -> dict[str, object]:
    return {"session_id": session_id, "cwd": str(directory), **extra}


def _expected_checklist(*, unreconciled: int) -> str:
    header = (
        f"reckon obligations for session {SESSION} (project {PROJECT}): "
        "1 outstanding, oldest <age>"
    )
    blocked = (
        f"- [blocked] {RUN_ID} ({NODE_ID}, <age> old): "
        "read <manifest>; resolve the blocker before resuming the run"
    )
    closure = (
        f"unreconciled runs: {unreconciled}; work the list to empty "
        "before ending the turn."
    )
    return f"{header}\n{blocked}\n{closure}\n{AUTHORITY_LINE}"


def _normalised(checklist: str, *, manifest: Path) -> str:
    """Replace the two wall-clock ages so the rest of the text compares exactly."""
    return AGE.sub("<age>", checklist).replace(str(manifest), "<manifest>")


def _age_seconds(rendered: str) -> int:
    """The seconds an age the hook rendered stands for, read back."""
    return sum(
        int(value) * {"d": 86_400, "h": 3_600, "m": 60, "s": 1}[unit]
        for value, unit in re.findall(r"(\d+)([dhms])", rendered)
    )


def _pinned_harness_pid() -> int:
    """The pid the fixture registers as its harness, or an absent sentinel.

    The hook resolves the session by the pid that armed the fixture's follower,
    so a drive that names no identity of its own is given exactly that pid. A
    case that registers no follower has no identity to name, and returns the
    sentinel so the subprocess still names one rather than inheriting the
    runner's CLAUDE_PID.
    """
    for row in runs.list_followers(PROJECT):
        if row.get("session") == SESSION:
            record = row.get("follower") and row["follower"]
            if not isinstance(record, dict):
                break
            try:
                owner = int(record.get("parent_pid") or 0)
            except (TypeError, ValueError):
                break
            if owner > 1:
                return owner
            break
    return _ABSENT_HARNESS_PID


def _registered_parent_pid() -> int:
    """The pid the follower registration names as the process that armed it."""
    owner = _pinned_harness_pid()
    if owner == _ABSENT_HARNESS_PID:
        raise AssertionError("the fixture registration is missing")
    return owner


# A harness version that exports no CLAUDE_PID is recognised by the hook's
# ancestry walk: the nearest ancestor whose executable is named ``claude``. The
# wrapper's argv[0] names it ``claude`` while the real interpreter -- passed in
# as the last argument, since sys.executable reports the argv[0] here -- runs
# it, so the walk names this process and the follower it arms carries this pid.
_BARE_HARNESS_WRAPPER = """\
import os
import subprocess
import sys

from reckon.crew import runs


def main() -> int:
    mode, payload, hook, project, session, interpreter = sys.argv[1:7]
    os.environ["RECKON_FOLLOWER_OWNER"] = runs._format_follower_owner(
        (os.getpid(), runs._process_start_time(os.getpid()) or "")
    )
    environment = dict(os.environ)
    environment.pop("CLAUDE_PID", None)
    with runs.follower_claim(project, session):
        completed = subprocess.run(
            [interpreter, hook, "--hook", mode],
            input=payload,
            capture_output=True,
            text=True,
            env=environment,
        )
    sys.stdout.write(completed.stdout)
    sys.stderr.write(completed.stderr)
    return completed.returncode


raise SystemExit(main())
"""


def _hook_under_bare_harness(
    mode: str, payload: dict[str, object], *, tmp_path: Path
) -> subprocess.CompletedProcess[str]:
    """Drive the hook with no CLAUDE_PID, under a ``claude``-named ancestor."""
    wrapper = tmp_path / "bare_harness.py"
    wrapper.write_text(_BARE_HARNESS_WRAPPER, encoding="utf-8")
    # This drive skips ``_hook``, so it publishes the session's snapshot for the
    # current state itself, for the same reason ``_hook`` does.
    _publish_snapshot()
    environment = dict(os.environ)
    # Renaming argv[0] hides the interpreter's own directory from CPython, so
    # the virtual environment is found through the path rather than the layout.
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT), sysconfig.get_paths()["purelib"]]
    )
    return subprocess.run(
        [
            str(tmp_path / "claude"),
            str(wrapper),
            mode,
            json.dumps(payload),
            str(HOOK),
            PROJECT,
            SESSION,
            sys.executable,
        ],
        executable=sys.executable,
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )


def test_prompt_mode_injects_the_checklist_for_a_coordinating_session(
    repository: Path, tmp_path: Path
) -> None:
    _blocked_run(repository, tmp_path)
    with runs.follower_claim(PROJECT, SESSION):
        completed = _hook("prompt", _prompt_payload(repository, "harness-session"))

    assert completed.returncode == 0
    assert completed.stderr == ""
    emitted = json.loads(completed.stdout)
    checklist = emitted["hookSpecificOutput"]["additionalContext"]
    assert checklist.strip(), "an obligations payload must inject a non-empty checklist"
    assert set(emitted["hookSpecificOutput"]) == {
        "hookEventName",
        "additionalContext",
    }
    assert emitted["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert _normalised(checklist, manifest=tmp_path / "manifests" / f"{RUN_ID}.md") == (
        _expected_checklist(unreconciled=1)
    )
    assert checklist.endswith(AUTHORITY_LINE)


def test_stop_mode_blocks_while_obligations_remain_and_your_own_continuation_stops_it(
    repository: Path, tmp_path: Path
) -> None:
    _blocked_run(repository, tmp_path)
    manifest = tmp_path / "manifests" / f"{RUN_ID}.md"
    with runs.follower_claim(PROJECT, SESSION):
        first = _hook("stop", _stop_payload(repository, "harness-session"))
        continued = _hook(
            "stop",
            _stop_payload(repository, "harness-session", stop_hook_active=True),
        )

    assert first.returncode == 0
    decision = json.loads(first.stdout)
    assert set(decision) == {"decision", "reason"}
    assert decision["decision"] == "block"
    assert _normalised(decision["reason"], manifest=manifest) == (
        _expected_checklist(unreconciled=1)
    )

    assert continued.returncode == 0
    assert continued.stdout == ""
    assert continued.stderr == ""


def test_a_session_with_no_obligations_is_silent_in_both_modes(
    repository: Path,
) -> None:
    with runs.follower_claim(PROJECT, SESSION):
        prompting = _hook("prompt", _prompt_payload(repository, "harness-session"))
        stopping = _hook("stop", _stop_payload(repository, "harness-session"))

    assert prompting.returncode == 0
    assert prompting.stdout == ""
    assert stopping.returncode == 0
    assert stopping.stdout == ""


def test_a_directory_outside_the_mounts_is_silent(
    tmp_path: Path, config_home: Path
) -> None:
    outside = tmp_path / "not-a-checkout"
    outside.mkdir()

    prompting = _hook("prompt", _prompt_payload(outside, "harness-session"))
    stopping = _hook("stop", _stop_payload(outside, "harness-session"))

    assert prompting.returncode == 0
    assert prompting.stdout == ""
    assert stopping.returncode == 0
    assert stopping.stdout == ""


def test_a_follower_armed_by_this_session_names_it_and_another_sessions_does_not(
    repository: Path, tmp_path: Path
) -> None:
    _blocked_run(repository, tmp_path)
    with runs.follower_claim(PROJECT, SESSION):
        owner = _registered_parent_pid()
        ours = _hook(
            "prompt",
            _prompt_payload(repository, "harness-not-the-crew-session-name"),
            claude_pid=owner,
        )
        unrelated = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
        )
        try:
            theirs = _hook(
                "prompt",
                _prompt_payload(repository, "harness-not-the-crew-session-name"),
                claude_pid=unrelated.pid,
            )
        finally:
            unrelated.kill()
            unrelated.wait()

    assert owner > 1
    assert ours.returncode == 0
    assert json.loads(ours.stdout)["hookSpecificOutput"]["additionalContext"].endswith(
        AUTHORITY_LINE
    )
    assert theirs.returncode == 0
    assert theirs.stdout == ""


def test_the_ancestry_walk_resolves_a_session_when_the_harness_exports_no_pid(
    repository: Path, tmp_path: Path
) -> None:
    """A harness that exports no CLAUDE_PID is recognised from its own process.

    The hook's fallback names the nearest ancestor whose executable is
    ``claude``, for harness versions that do not export a pid. Every other case
    here pins CLAUDE_PID itself, so without this one that branch is driven by no
    test. The wrapper carries ``claude`` as its argv[0] and arms the follower
    from inside that process, so the registration's owner is exactly the pid the
    walk finds and the injection proves the fallback resolved the session rather
    than the drive merely staying silent.
    """
    _blocked_run(repository, tmp_path)
    manifest = tmp_path / "manifests" / f"{RUN_ID}.md"

    completed = _hook_under_bare_harness(
        "prompt", _prompt_payload(repository, "harness-session"), tmp_path=tmp_path
    )

    assert completed.returncode == 0
    assert completed.stderr == ""
    emitted = json.loads(completed.stdout)
    checklist = emitted["hookSpecificOutput"]["additionalContext"]
    assert _normalised(checklist, manifest=manifest) == _expected_checklist(
        unreconciled=1
    )


def _real_home_traces() -> list[str]:
    """This module's own traces in the real home and the settings files.

    The hook resolves its configuration through a synthesised home, so a write it
    leaked would land under the real home naming an identifier this test minted.
    Searching for those, rather than stamping the real home and the two settings
    files by mtime and size, keeps a peer session -- which churns the real crew
    tree continuously -- from failing this guard for a write this test did not
    make. The settings files are read as single files, and the crew home only
    under ``live/`` and ``watch/``, where a leaked pointer, registration or duty
    digest would land, never the hundreds of thousands of durable files under
    ``runs/``, ``reports/`` and ``reviews/``.
    """
    home = Path(os.path.expanduser("~"))
    needles = (
        PROJECT,
        SESSION,
        RUN_ID,
        NODE_ID,
        FIRST_RUN_ID,
        FIRST_NODE_ID,
        SECOND_RUN_ID,
        SECOND_NODE_ID,
        SCORING_RUN_ID,
        SCORING_NODE_ID,
    )
    return traces_naming(
        home,
        (
            ".config/reckon/crew/live",
            ".config/reckon/crew/watch",
            ".claude/settings.json",
            ".claude/settings.local.json",
        ),
        needles,
    )


def test_the_real_settings_home_is_never_read_or_written(
    repository: Path, tmp_path: Path
) -> None:
    before = _real_home_traces()

    _blocked_run(repository, tmp_path)
    with runs.follower_claim(PROJECT, SESSION):
        _hook("prompt", _prompt_payload(repository, "harness-session"))
        _hook("stop", _stop_payload(repository, "harness-session"))

    assert _real_home_traces() == before


def test_no_follower_leaves_the_hook_silent(repository: Path, tmp_path: Path) -> None:
    """A session that armed no follower is not coordinating, so both modes are quiet.

    The recorded run is live and blocked, so the silence is the missing
    registration rather than an empty fleet: with a follower the same payload
    blocks in stop mode.
    """
    _blocked_run(repository, tmp_path)
    prompting = _hook("prompt", _prompt_payload(repository, "harness-session"))
    stopping = _hook("stop", _stop_payload(repository, "harness-session"))

    assert prompting.returncode == 0
    assert prompting.stdout == ""
    assert prompting.stderr == ""
    assert stopping.returncode == 0
    assert stopping.stdout == ""
    assert stopping.stderr == ""


def test_each_held_worktree_keeps_its_own_run_scoped_line(
    repository: Path, tmp_path: Path
) -> None:
    """Each held worktree's remedy names its own run, so each keeps a line.

    Twenty-five promoted runs still hold their worktrees, and each row's
    remedy is now a sweep confined to that row's own run, so no two rows share
    a command and there is nothing for the collapse to fold. Every held run
    keeps its own line naming its own run and its own command; the two blocked
    runs keep theirs as before. The checklist therefore grows with the held
    population, and the line count is pinned exactly rather than bounded by the
    shared-line size the collapse used to guarantee. The retention ages are
    staggered newest-last, so the header's oldest figure is compared against
    the oldest member by value.
    """
    _retained_worktrees(repository, tmp_path, HELD_ITEMS)
    first_manifest = _blocked_run(
        repository, tmp_path, run_id=FIRST_RUN_ID, node_id=FIRST_NODE_ID
    )
    second_manifest = _blocked_run(
        repository, tmp_path, run_id=SECOND_RUN_ID, node_id=SECOND_NODE_ID
    )

    with runs.follower_claim(PROJECT, SESSION):
        completed = _hook("prompt", _prompt_payload(repository, "harness-session"))

    assert completed.returncode == 0
    assert completed.stderr == ""
    checklist = json.loads(completed.stdout)["hookSpecificOutput"]["additionalContext"]
    lines = checklist.splitlines()

    held = [line for line in lines if line.startswith("- [worktree-held]")]
    assert sorted(AGE.sub("<age>", line) for line in held) == sorted(
        (
            f"- [worktree-held] held-run-{index:02d} "
            f"(held-node-{index:02d}, <age> old): "
            f"reckon crew gc --repo {repository} --project {PROJECT} "
            f"--run held-run-{index:02d} --apply"
        )
        for index in range(HELD_ITEMS)
    )

    blocked = [line for line in lines if line.startswith("- [blocked]")]
    assert sorted(AGE.sub("<age>", line) for line in blocked) == sorted(
        [
            (
                f"- [blocked] {FIRST_RUN_ID} ({FIRST_NODE_ID}, <age> old): "
                f"read {first_manifest}; resolve the blocker before resuming the run"
            ),
            (
                f"- [blocked] {SECOND_RUN_ID} ({SECOND_NODE_ID}, <age> old): "
                f"read {second_manifest}; resolve the blocker before resuming the run"
            ),
        ]
    )

    assert lines[0].startswith(
        f"reckon obligations for session {SESSION} (project {PROJECT}): "
        f"{HELD_ITEMS + 2} outstanding, oldest "
    )
    rendered_oldest = _age_seconds(re.search(r"oldest (\S+)$", lines[0]).group(1))
    newest_member_age = HELD_OLDEST_AGE - HELD_AGE_STEP * (HELD_ITEMS - 1)
    assert rendered_oldest >= HELD_OLDEST_AGE
    assert rendered_oldest > newest_member_age
    assert checklist.endswith(AUTHORITY_LINE)
    # The header, one line per held run, the two blocked runs, the
    # unreconciled trailer and the authority line: exact, not a bound.
    assert len(lines) == HELD_ITEMS + 5


def test_two_refused_reviews_carry_their_own_run_command(
    repository: Path, tmp_path: Path
) -> None:
    """Each ended review run's duty names its own run and keeps its line.

    Both runs have ended without filing the record they owed, which is the
    state a coordinator is shown: a delivery still coming is left to the
    automatic promoter. A record never filed will not be filed now, so each
    duty reads refused and its remedy is the discard of that run, never a
    completion promotion refuses. The command names the run, so two reviews
    carry two different commands and there is nothing for a shared-command
    collapse to fold: each keeps its own line, run id and command.
    """
    _review_ready_run(repository, tmp_path, run_id=FIRST_RUN_ID, node_id=FIRST_NODE_ID)
    _review_ready_run(
        repository, tmp_path, run_id=SECOND_RUN_ID, node_id=SECOND_NODE_ID
    )

    with runs.follower_claim(PROJECT, SESSION):
        completed = _hook("prompt", _prompt_payload(repository, "harness-session"))

    assert completed.returncode == 0
    assert completed.stderr == ""
    checklist = json.loads(completed.stdout)["hookSpecificOutput"]["additionalContext"]
    lines = checklist.splitlines()

    review = [line for line in lines if line.startswith("- [review-refused]")]
    assert len(review) == 2, checklist
    commands = {line.rsplit("): ", 1)[1] for line in review}
    assert len(commands) == 2, (
        "each duty names its own run, so no two duties share a command"
    )
    assert "crew complete" not in checklist, checklist
    for run_id in (FIRST_RUN_ID, SECOND_RUN_ID):
        line = next(item for item in review if item.split()[2] == run_id)
        assert line.endswith(f"reckon crew discard --run {run_id}"), line
    assert lines[0].startswith(
        f"reckon obligations for session {SESSION} (project {PROJECT}): "
        "2 outstanding, oldest "
    )
    assert lines[-1] == AUTHORITY_LINE


def test_the_collapsed_line_reports_the_oldest_age_of_its_members() -> None:
    """The counted line carries the oldest member's age by value, not the newest.

    The two fixture ages render differently -- 3_000 seconds is ``50m0s`` and
    600 is ``10m0s`` -- so a line matching the oldest age can only have read
    the oldest member.
    """
    command = "reckon crew gc --repo /tmp/held-repo --project hook-fixture --apply"
    payload = {
        "project": PROJECT,
        "session": SESSION,
        "obligations": [
            {
                "kind": "worktree-held",
                "run_id": "held-oldest",
                "node": "held-oldest-node",
                "age_seconds": 3_000,
                "next_command": command,
            },
            {
                "kind": "worktree-held",
                "run_id": "held-newest",
                "node": "held-newest-node",
                "age_seconds": 600,
                "next_command": command,
            },
        ],
        "summary": {"count": 2, "oldest_age_seconds": 3_000, "unreconciled_runs": 0},
    }

    collapsed = [
        line
        for line in format_checklist(payload).splitlines()
        if line.startswith("- [worktree-held]")
    ]

    assert collapsed == [f"- [worktree-held] 2 items (oldest 50m0s old): {command}"]


def test_prompt_mode_speaks_on_a_changed_duty_set_and_is_quiet_on_a_repeated_one(
    repository: Path, tmp_path: Path, config_home: Path
) -> None:
    """The third drive is what makes the second drive's silence mean anything.

    A silent second drive on its own proves nothing, because a session the hook
    cannot resolve is silent too. The same fixture gains one more duty before
    the third drive, and the hook speaks again over the same registration -- so
    the second drive was quiet because the set had not moved, not because
    nothing was there to say.
    """
    _blocked_run(repository, tmp_path)
    digest_file = digest_path(PROJECT, SESSION)

    with runs.follower_claim(PROJECT, SESSION):
        first = _hook("prompt", _prompt_payload(repository, "harness-session"))
        assert digest_file.is_file(), "the prompt drive must record its digest"
        first_digest = digest_file.read_text(encoding="utf-8").strip()
        first_stamp = _stamp(digest_file)
        repeated = _hook("prompt", _prompt_payload(repository, "harness-session"))
        repeated_stamp = _stamp(digest_file)
        _blocked_run(repository, tmp_path, run_id=SECOND_RUN_ID, node_id=SECOND_NODE_ID)
        changed = _hook("prompt", _prompt_payload(repository, "harness-session"))

    assert first.returncode == 0
    assert first.stderr == ""
    injected = json.loads(first.stdout)["hookSpecificOutput"]["additionalContext"]
    assert RUN_ID in injected
    assert first_digest, "the digest is the record of what was injected"
    # Where the record lives is part of the contract: under the config home,
    # beside the registration of the session it describes.
    assert digest_file.parent == runs.follower_lock_path(PROJECT, SESSION).parent
    assert config_home in digest_file.parents

    assert repeated.returncode == 0
    assert repeated.stdout == ""
    assert repeated.stderr == ""
    assert repeated_stamp == first_stamp, (
        "a repeated duty set must not rewrite the record it matched"
    )

    assert changed.returncode == 0
    assert changed.stderr == ""
    checklist = json.loads(changed.stdout)["hookSpecificOutput"]["additionalContext"]
    assert RUN_ID in checklist
    assert SECOND_RUN_ID in checklist
    assert digest_file.read_text(encoding="utf-8").strip() != first_digest


def test_an_age_that_moved_alone_does_not_re_inject(
    repository: Path, tmp_path: Path, config_home: Path
) -> None:
    """A duty whose age grew is the same duty, so it is not read out twice.

    The age is shown to have moved rather than assumed to have: the derivation
    the hook itself reads is asked again after the manifest is backdated, and
    it reports the older figure while the hook stays quiet.
    """
    manifest = _blocked_run(repository, tmp_path)

    with runs.follower_claim(PROJECT, SESSION):
        first = _hook("prompt", _prompt_payload(repository, "harness-session"))
        aged = time.time() - 900
        os.utime(manifest, (aged, aged))
        moved = obligations_view(PROJECT, SESSION)
        again = _hook("prompt", _prompt_payload(repository, "harness-session"))

    assert first.stdout, "the first drive must inject for this case to bite"
    assert moved["obligations"][0]["age_seconds"] >= 900
    assert again.returncode == 0
    assert again.stdout == ""
    assert again.stderr == ""


def test_the_digest_does_not_silence_the_stop_mode(
    repository: Path, tmp_path: Path, config_home: Path
) -> None:
    """A stop is a verdict on the turn, not a repeat of a checklist.

    The two modes keep separate records. The prompt drive records the set it
    injected; the stop that follows it reads the very same duties, and the
    block must still fire, because a stop allowed over outstanding work is the
    forgetting this hook exists to prevent. A stop record shared with the
    prompt path would compare this list against the injection it just saw and
    stay silent.
    """
    _blocked_run(repository, tmp_path)

    with runs.follower_claim(PROJECT, SESSION):
        prompting = _hook("prompt", _prompt_payload(repository, "harness-session"))
        stopping = _hook("stop", _stop_payload(repository, "harness-session"))

    assert prompting.stdout, "the prompt drive must inject for this case to bite"
    assert stopping.returncode == 0
    assert json.loads(stopping.stdout)["decision"] == "block"


def test_the_stop_hook_blocks_once_per_unchanged_duty_list(
    repository: Path, tmp_path: Path, config_home: Path
) -> None:
    """Only a growing age does not make a duty list new.

    The prompt drive shows the list at a turn's opening, as a session's turn
    does, and then three stops read the same duties while the manifest's age
    and the overdue figure it produces grow between them. Across the three
    stops the hook blocks at most once: the first is a verdict on the turn,
    and the next two would repeat it for a figure that moved and nothing else.
    A duty arriving beside the first is a different set, so the stop that sees
    it blocks again.
    """
    manifest = _blocked_run(repository, tmp_path)

    with runs.follower_claim(PROJECT, SESSION):
        prompting = _hook("prompt", _prompt_payload(repository, "harness-session"))
        assert prompting.stdout, "the prompt drive must inject for this case to bite"

        stops = [_hook("stop", _stop_payload(repository, "harness-session"))]
        for age in (900, 1800):
            moment = time.time() - age
            os.utime(manifest, (moment, moment))
            # The snapshot is republished by each drive, so this view and the
            # hook read the same aged figure rather than a stale one.
            view = obligations_view(PROJECT, SESSION)
            assert view["obligations"][0]["age_seconds"] >= age, (
                "the overdue figure must have grown for the repeated stops to "
                "say anything about the list being unchanged"
            )
            stops.append(_hook("stop", _stop_payload(repository, "harness-session")))

    assert [stop.returncode for stop in stops] == [0, 0, 0]
    spoken = [stop for stop in stops if stop.stdout.strip()]
    assert len(spoken) == 1, (
        "one unchanged duty list must be refused at most once; the recorded "
        f"blocks were {[json.loads(stop.stdout) for stop in spoken]}"
    )
    assert json.loads(spoken[0].stdout)["decision"] == "block"
    for quiet in stops:
        if not quiet.stdout.strip():
            assert quiet.stderr == ""

    _blocked_run(repository, tmp_path, run_id=SECOND_RUN_ID, node_id=SECOND_NODE_ID)
    with runs.follower_claim(PROJECT, SESSION):
        gained = _hook("stop", _stop_payload(repository, "harness-session"))

    assert gained.returncode == 0
    assert json.loads(gained.stdout)["decision"] == "block", (
        "a list that gained a duty is a different list and must block again"
    )


def test_a_duty_that_empties_and_returns_is_refused_again_by_the_stop_mode(
    repository: Path, tmp_path: Path, config_home: Path
) -> None:
    """The stop record clears with the list, so a returned duty blocks again.

    A stop over an empty list notices the emptying and clears both records. The
    same duty returning later is then refused once more rather than compared
    against the set the earlier stop recorded and read as a repeat.
    """
    _blocked_run(repository, tmp_path)
    pointer = runs.pointer_path(RUN_ID)

    with runs.follower_claim(PROJECT, SESSION):
        first = _hook("stop", _stop_payload(repository, "harness-session"))
        assert json.loads(first.stdout)["decision"] == "block", (
            "the first stop must block for the returned-duty case to bite"
        )

        pointer.unlink()
        assert obligations_view(PROJECT, SESSION)["obligations"] == [], (
            "the removed run must leave the session owing nothing"
        )
        emptied = _hook("stop", _stop_payload(repository, "harness-session"))
        assert emptied.returncode == 0
        assert emptied.stdout == "", "a stop over no duties is not a verdict"

        _blocked_run(repository, tmp_path)
        returned = _hook("stop", _stop_payload(repository, "harness-session"))

    assert returned.returncode == 0
    assert json.loads(returned.stdout)["decision"] == "block", (
        "the returned duty must be refused again"
    )


def test_a_lapsed_deferral_blocks_the_stop_again(
    repository: Path, tmp_path: Path, config_home: Path
) -> None:
    """An acknowledgement defers a duty; it does not excuse it for good.

    Three stops over one blocked run: the first refuses the turn and records
    the set; the second is allowed because an acknowledgement in force defers
    the duty; the third runs after that deferral has lapsed, and the duty is
    back in the list under the same identity the first stop refused. A stop
    record left standing across the deferral would read the returned duty as
    the set it already blocked over and never refuse it again, so the lapse
    would be silent. The record is cleared when no duty is held open, and the
    lapsed duty is refused once more.

    The second and third drives publish no new snapshot. An acknowledgement is
    recorded on the run's live pointer without republishing the session's
    snapshot -- that is the gap ``reapply_acknowledgements`` exists to close --
    so republishing here would put the deferred duty out of the list by a
    different route and the case would prove nothing about the stop record.
    """
    _blocked_run(repository, tmp_path)
    now = datetime.now(tz=UTC)

    with runs.follower_claim(PROJECT, SESSION):
        first = _hook("stop", _stop_payload(repository, "harness-session"))
        assert json.loads(first.stdout)["decision"] == "block", (
            "the first stop must block for the lapsed-deferral case to bite"
        )

        runs.record_run_acknowledgement(
            RUN_ID, "waiting on a peer", (now + timedelta(hours=1)).isoformat()
        )
        deferred = _hook(
            "stop", _stop_payload(repository, "harness-session"), publish=False
        )
        assert deferred.returncode == 0
        assert deferred.stdout == "", "an acknowledged duty must not hold the turn open"

        # A second acknowledgement replaced the first: the recorded deadline is
        # now behind the clock, which is the same state a deferral reaches by
        # itself when its own deadline passes.
        runs.record_run_acknowledgement(
            RUN_ID, "lapsed", (now - timedelta(hours=1)).isoformat()
        )
        assert obligations_view(PROJECT, SESSION)["obligations"], (
            "the run must still owe the duty for this case to show a refusal"
        )
        lapsed = _hook(
            "stop", _stop_payload(repository, "harness-session"), publish=False
        )

    assert lapsed.returncode == 0
    assert lapsed.stdout, (
        "the duty returning after its deferral lapsed must be refused again; "
        "the stop stayed silent"
    )
    assert json.loads(lapsed.stdout)["decision"] == "block"


def test_a_duty_that_empties_and_returns_is_injected_again(
    repository: Path, tmp_path: Path, config_home: Path
) -> None:
    """A returned duty must speak, so an emptied list must clear the record.

    Three drives over one registration and one session: the first injects a
    blocked duty and records its digest, the second is silent because the run's
    pointer is gone and the session owes nothing, and the third must inject the
    same duty again. The reappearance is the same duty in the digest's own
    terms -- the digest of the restored set is compared against the recorded
    one before the third drive -- because the defect is precisely that a
    returning duty matches the record the emptied list left behind and is
    never spoken again.
    """
    _blocked_run(repository, tmp_path)
    digest_file = digest_path(PROJECT, SESSION)
    pointer = runs.pointer_path(RUN_ID)

    with runs.follower_claim(PROJECT, SESSION):
        first = _hook("prompt", _prompt_payload(repository, "harness-session"))
        assert first.stdout, "the first drive must inject for this case to bite"
        recorded = digest_file.read_text(encoding="utf-8").strip()
        assert recorded == duty_digest(
            obligations_view(PROJECT, SESSION)["obligations"]
        ), "the record must be the digest of the set that was injected"

        pointer.unlink()
        assert obligations_view(PROJECT, SESSION)["obligations"] == [], (
            "the removed run must leave the session owing nothing, or the "
            "second drive's silence proves nothing"
        )
        emptied = _hook("prompt", _prompt_payload(repository, "harness-session"))

        assert emptied.returncode == 0
        assert emptied.stdout == ""
        assert emptied.stderr == ""

        _blocked_run(repository, tmp_path)
        assert (
            duty_digest(obligations_view(PROJECT, SESSION)["obligations"]) == recorded
        ), (
            "the reappearing duty must be digest-identical to the injected one, "
            "or this case cannot show a stale record swallowing it"
        )
        returned = _hook("prompt", _prompt_payload(repository, "harness-session"))

    assert returned.returncode == 0
    assert returned.stderr == ""
    assert returned.stdout, "the returned duty must be injected again"
    checklist = json.loads(returned.stdout)["hookSpecificOutput"]["additionalContext"]
    assert RUN_ID in checklist


def test_an_emptied_list_seen_first_by_the_stop_mode_still_frees_the_injection(
    repository: Path, tmp_path: Path, config_home: Path
) -> None:
    """The event that sees the list empty is whichever fires first, so both clear.

    The prompt is not guaranteed to be the mode that observes the emptying: a
    duty can be drained, the turn ended over an empty list, and the same duty
    return before the next prompt. The record is cleared on the empty list in
    either mode, so the stop drive's silence over nothing does not become the
    prompt drive's silence over something.
    """
    _blocked_run(repository, tmp_path)
    digest_file = digest_path(PROJECT, SESSION)
    pointer = runs.pointer_path(RUN_ID)

    with runs.follower_claim(PROJECT, SESSION):
        first = _hook("prompt", _prompt_payload(repository, "harness-session"))
        assert first.stdout, "the first drive must inject for this case to bite"

        pointer.unlink()
        stopping = _hook("stop", _stop_payload(repository, "harness-session"))
        assert stopping.returncode == 0
        assert stopping.stdout == "", "a stop over no duties is not a verdict"
        assert digest_file.read_text(encoding="utf-8").strip() == "", (
            "the stop that sees the emptied list must clear the record too"
        )

        _blocked_run(repository, tmp_path)
        returned = _hook("prompt", _prompt_payload(repository, "harness-session"))

    assert returned.returncode == 0
    assert returned.stderr == ""
    assert returned.stdout, "the returned duty must be injected again"
    checklist = json.loads(returned.stdout)["hookSpecificOutput"]["additionalContext"]
    assert RUN_ID in checklist


def test_a_review_command_in_the_checklist_names_no_lane(
    repository: Path,
    tmp_path: Path,
    config_home: Path,
    local_lane_config: Path,
) -> None:
    """A new-work dispatch printed for a coordinator names no lane.

    The composed command the obligations reader derives names the backend the
    run was carried on; that composition is asserted first, so a strip cannot
    pass by having nothing to strip. What the hook injects is a command a
    coordinator types to dispatch new work, so it names no lane and the picker
    chooses one or holds; the rest of the command is byte for byte as composed,
    even though the host declares a local lane (the fixture would let the old
    rewrite fire).
    """
    _scoring_run(
        repository,
        tmp_path,
        run_id=SCORING_RUN_ID,
        node_id=SCORING_NODE_ID,
        backend=FOREIGN_BACKEND,
    )
    composed = recovery.classify_pointer(runs.read_pointer(SCORING_RUN_ID))[
        "next_action"
    ]
    assert f"--backend {FOREIGN_BACKEND}" in composed, (
        "the composed review dispatch must name the run's own backend for this "
        "case to bite"
    )

    with runs.follower_claim(PROJECT, SESSION):
        completed = _hook("prompt", _prompt_payload(repository, "harness-session"))

    assert completed.returncode == 0
    assert completed.stderr == ""
    checklist = json.loads(completed.stdout)["hookSpecificOutput"]["additionalContext"]
    review = [
        line for line in checklist.splitlines() if line.startswith("- [review-missing]")
    ]
    assert len(review) == 1, checklist
    injected = review[0].split("): ", 1)[1]
    assert FOREIGN_BACKEND not in injected
    assert "--local" not in injected
    assert injected == composed.replace(f" --backend {FOREIGN_BACKEND}", "")
