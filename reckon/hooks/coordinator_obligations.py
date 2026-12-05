#!/usr/bin/env python3
"""Put a coordinator's reckon obligations in front of it, every turn.

A coordinator's duties live in its own context, so a coordinator forgets: a
turn can end over an unpromoted run, an unanswered blocker, or a review nobody
dispatched. This hook binds the harness to the lists every followed project's
watch producer publishes for this session, injected as one checklist at
the open of every turn, and re-raised when the session tries to stop with
duties remaining.

Two modes, selected by ``--hook``:

- ``prompt`` — wired as SessionStart and UserPromptSubmit. Reads the session's
  published snapshots and prints their checklist as ``additionalContext`` so the
  duties open the turn and survive compaction. Nothing is derived here: the
  snapshot module is loaded by file path and the derivation modules are never
  imported, so a turn's opening reads only registrations, published answers
  and the state needed to recheck their rows. A snapshot that is not fresh is answered by one line naming
  the reason and the remedy that matches the reading: the command that arms
  the seat when no producer lease is live, and this session's own follower
  when a live producer stands behind a snapshot gone stale because the session
  stopped its follower. When this session has a live session host, that host
  re-arms the follower on the next dispatch, so the line names the host instead
  of giving a manual follower command. The exception is a producer reload in progress,
  which shows the last snapshot's checklist headed by its age and the words
  ``producer reloading`` with no remedy, because the replacement is already on
  its way and cycling the seat would be the wrong thing to do. The hook never
  writes the snapshot itself. A worktree-held row is rechecked as it is read,
  against the run's committed record and the tree on disk, because a promotion
  can release that tree between the sweep and the read; a row whose tree the
  fleet has released is dropped, at a cost of one stat per row.
  It speaks when the duties *change* and stays quiet otherwise: a checklist
  repeated at the open of every turn is one a coordinator learns to skip. The
  session's last-injected set of duty identities, including project in a
  combined answer, is kept beside that
  session's follower registration, and an injection happens only when a duty
  has appeared or gone since the last one, or when the reload state under the
  list has changed -- entering a reload and coming back from one are each
  said once, because the sentence over the duties changed even though the set
  did not. An age that moved without either moving is not a change worth
  saying again. A list that empties clears that record, because emptying is
  the one change a comparison cannot record: a duty that went away and
  returned would otherwise match the set left behind and never be spoken
  again.
- ``stop`` — wired as Stop. Prints ``{"decision": "block", "reason": ...}``
  while duties remain, so the turn cannot end into forgotten work. It reads the
  same snapshot as the prompt path and blocks on what that snapshot lists,
  except the duty kinds a reflex already owns and retries, which are listed but
  never hold a turn open, and except the duties an acknowledgement recorded
  after the snapshot was computed defers, which are re-read from the live
  pointers as the hook refuses. When the snapshot is not fresh for any reason it
  derives inline under a bounded budget instead, and if that budget runs out it
  allows the stop with one line naming the not-fresh reason, so no producer
  state can trap a coordinator. A live station's retained answer has its own
  freshness clock: past the snapshot window it also requires that derivation,
  regardless of how recently the station's heartbeat was written.
  The block fires at most once per unchanged
  list: the mode records the duty set it last refused a turn over and stays
  silent when that set is read again, so a growing age or overdue figure — the
  only thing that changes about a list nobody has added to — does not re-block.
  A list that gains or loses a duty is a different set and blocks again, and an
  emptied list clears the record so a duty that drains and returns is refused
  once more. That record is the stop mode's own, not the prompt mode's: the
  prompt path injects the very list a stop that follows it reads, so comparing
  against the prompt record would let every stop after an injection through.
  ``stop_hook_active`` still marks a turn that already continued on a blocking
  reason, and both guards run, so neither a re-fired stop nor a repeated list
  can loop.

A command the hook prints is one a coordinator may type, so it edits the lane a
composed remedy names. A remedy that dispatches new work — a review, a new node
— names no lane, so the picker chooses one or holds, and a lane a caller names
stays the caller's to name. A remedy that continues an existing run keeps the
lane that run was carried on, because the run's own session and state live
there. Both modes print a checklist through the same formatting, so both carry
that edit.

Silence is a mode of operation here, not a failure. A working directory
outside the registered mounts, or a session that armed no follower, both mean
this session is not coordinating, and both are quiet. Every path exits 0: a
hook that breaks the session it guards is worse than a hook that says nothing.

Session resolution.  The harness identifies a session by its own session id;
reckon identifies fleet work by a crew session, which is the name that
session's follower registered under. The two are matched through the follower
registration itself: a follower records the process that armed it, so a
registration is this session's when that process descends from this session's
``claude`` process. A registration is also accepted when its session name is
the harness session id verbatim, which is how a session that named its crew
session after itself reads back.
"""

from __future__ import annotations

import datetime as _datetime
import hashlib
import importlib.util
import json
import os
import re
import shlex
import signal
import sys
import time
from collections.abc import Mapping, Sequence
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple

_bootstrap_path = Path(__file__).with_name("interpreter_bootstrap.py")
_bootstrap_spec = importlib.util.spec_from_file_location(
    "interpreter_bootstrap", _bootstrap_path
)
_bootstrap = importlib.util.module_from_spec(_bootstrap_spec)
_bootstrap_spec.loader.exec_module(_bootstrap)
_bootstrap_error = _bootstrap.ensure_interpreter(__file__)
if _bootstrap_error:
    raise SystemExit(_bootstrap_error)

UTC = _datetime.UTC
datetime = _datetime.datetime

# The checklist's framing is fixed by the hook's external contract.
# It is repeated verbatim in the tests, so a change here is a contract change.
AUTHORITY_LINE = "mirror these into your task list; reckon's list is the authority"

# The snapshot reader is loaded from its file rather than imported as
# ``reckon.crew.obligation_snapshot``: reaching it through the crew facade --
# ``reckon/crew.py`` -- would import every concern module, the plan, backend and
# ledger derivations included, which is the cost this hook exists to avoid. The
# module is stdlib-only, so loading it by path keeps the prompt path inside the
# standard library plus the formatting here.
_SNAPSHOT_MODULE_NAME = "reckon.crew.obligation_snapshot"
_SESSION_HOST_STATE_DIR_ENV = "RECKON_SESSION_HOST_STATE_DIR"


@cache
def snapshot_module() -> Any:
    """The snapshot reader, loaded by file path when nothing has loaded it.

    An instance ``sys.modules`` already holds is reused rather than replaced:
    the producer reaches this module through ``reckon.crew`` and keeps its
    per-project sweep memory (``_SWEEPS``) on the instance it reaches, so a
    second copy here would split a process into two readers that disagree
    about what a sweep has published. Reaching the module through the facade
    is still avoided -- that would import every concern module -- and the path
    load runs only when no instance is registered at all. Registration
    precedes ``exec_module`` so the module's own name resolves while its body
    runs.
    """
    loaded = sys.modules.get(_SNAPSHOT_MODULE_NAME)
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().parents[1] / "crew" / "obligation_snapshot.py"
    specification = importlib.util.spec_from_file_location(_SNAPSHOT_MODULE_NAME, path)
    if specification is None or specification.loader is None:
        raise ImportError(f"cannot load the snapshot reader from {path}")
    module = importlib.util.module_from_spec(specification)
    sys.modules[_SNAPSHOT_MODULE_NAME] = module
    specification.loader.exec_module(module)
    return module


# How far up a process tree the ownership walk climbs before giving up. The
# measured shape is arming shell -> claude process, so one hop covers it; the
# bound only keeps a pathological tree from spinning inside a hook.
_OWNERSHIP_DEPTH = 12

# The stop path derives inline when the snapshot is not fresh. A bounded wait
# is what keeps a stalled machine from trapping a coordinator behind a hook:
# the derivation is measured in seconds, and when the budget runs out the stop
# is allowed with one line naming the not-fresh reason. Tests override the
# budget through the environment to exercise that branch.
STOP_DERIVATION_BUDGET_SECONDS = 5.0
STOP_DERIVATION_BUDGET_ENV = "RECKON_STOP_DERIVATION_BUDGET_SECONDS"


class _DerivationBudgetError(Exception):
    """Raised inside the stop hook when the inline derivation runs out of time."""


def stop_derivation_budget() -> float:
    """The inline derivation's budget in seconds, honouring the test override."""
    from reckon.env_duration import read_duration_override

    return read_duration_override(
        STOP_DERIVATION_BUDGET_ENV, STOP_DERIVATION_BUDGET_SECONDS, 0, False
    )


def _obligations_module():
    """The obligations derivation module, imported where it is used, not before.

    Kept out of every other path on purpose: a prompt turn reaches none of the
    derivation modules, and only a stop that must derive, or must re-read the
    deferrals a snapshot may predate, pays for loading them.
    """
    from reckon.crew import obligations as module

    return module


def _obligations_view():
    """The obligations derivation itself."""
    return _obligations_module().obligations


def derive_within_budget(
    project: str, session: str, budget: float
) -> dict[str, Any] | None:
    """Derive one session's duties under a wall-clock budget, or None.

    The derivation is imported inside the timed region because the import is
    part of the cost the budget bounds. A budget of zero or less runs nothing,
    which is how the over-budget branch is exercised without depending on a
    race. The alarm needs the main thread, where a hook always runs; a caller
    on another thread cannot arm it and derives unbounded rather than going
    without an answer.
    """
    if budget <= 0:
        return None
    alarm = getattr(signal, "SIGALRM", None)
    if alarm is None:
        return _obligations_view()(project, session)

    def _expired(signum: int, frame: Any) -> None:
        raise _DerivationBudgetError

    try:
        previous = signal.signal(alarm, _expired)
    except ValueError:
        return _obligations_view()(project, session)
    try:
        signal.setitimer(signal.ITIMER_REAL, budget)
        return _obligations_view()(project, session)
    except _DerivationBudgetError:
        return None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(alarm, previous)


# The duty kinds listed but never holding a stop open. A queued review's work
# is already owned by a reflex that retries, a review in flight is that same
# reflex's reviewer running and named by the row's own text as a thing to read
# rather than to shorten, a queued run waits on the lane's own admission pass, a
# stalled run is one that pass could launch and did not, an unreadable record is
# a reading of a file caught mid-write rather than a duty the coordinator can
# act on, an index that stages a path HEAD still holds belongs to the project
# rather than to any run's work, a repair round is a worker the reflex resumed
# and will re-fire when the round ends, and a route the picker defaulted is a
# notice about a run that is working rather than a debt, so blocking would ask a
# coordinator to act on a condition no run of this session created. A disk
# reading the sampler has not published is the same shape of duty: it names no
# run, no session owns the sampler, and the row names the process and the
# reading's age so a coordinator can say what is wrong without being able to
# clear it. Only a published reading that is low on space is a duty here, and
# that row still holds the turn.
# Mirrors the derivation's own vocabulary, which cannot be imported here on the
# paths that read a fresh snapshot.
_NON_BLOCKING_KINDS = frozenset(
    {
        "review-queued",
        "review-in-flight",
        "run-queued",
        "run-stalled",
        "unreadable-review-record",
        "index-lags-head",
        "repair-round",
        "scope-held",
        "route-defaulted",
        "node-disk-stale",
        "node-disk-missing",
        "node-disk-unreadable",
    }
)

# The waiting kinds the checklist still names row by row. A skipped review
# record is the one non-blocking duty whose row is the only place its subject
# appears: the collapsed line counts "unreadable-review-record 1" with no path,
# and a reader given a count cannot read that record again once its writer
# finishes or remove the file left half-written. It is named while the stop
# still treats it as seen-and-let-through, because the coordinator's act is one
# it can take — the record may be served by a writer still finishing — rather
# than one the turn must be refused for.
_NAMED_WAIT_KINDS = frozenset({"unreadable-review-record"})

#: The duty kind a launch that ended before reaching a model owes. Its line
#: carries the recorded cause, because the remedy it names gives up on the run
#: and a coordinator taking that step needs to know what failed.
_LAUNCH_FAILED_DUTY_KIND = "launch-failed"

# A session worktree's directory component is the repository name plus a short
# hex digest, e.g. ``reckon-c8f839407e49``.
_WORKTREE_COMPONENT = ".reckon-worktrees"


def _config_home() -> Path:
    env = os.environ.get("RECKON_HOME")
    if env:
        return Path(env).expanduser().resolve()
    xdg = Path.home() / ".config" / "reckon"
    if xdg.exists():
        return xdg
    return Path.home() / "docs-server"


def _mounts() -> dict[str, Path]:
    """Read the mounts file as project name -> docs directory.

    A mounts file that cannot be read resolves to no projects, and a directory
    in no project is silent.
    """
    path = Path(os.environ.get("RECKON_MOUNTS_PATH") or _config_home() / "mounts.json")
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    mounts: dict[str, Path] = {}
    for project, value in raw.items():
        if not isinstance(project, str) or not isinstance(value, str):
            continue
        try:
            mounts[project] = Path(value).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
    return mounts


def _repository_named_by_worktree(cwd: Path) -> str | None:
    """The repository a session worktree path names, or None.

    Session worktrees sit beside the repository at
    ``<repo-parent>/.reckon-worktrees/<repo>-<digest>/<session>/...``, so the
    component under ``.reckon-worktrees`` names the repository the tree
    belongs to. Reading the name from the path keeps git off this path
    entirely, and a mount still has to match the name before anything is
    resolved.
    """
    parts = cwd.parts
    for index, part in enumerate(parts):
        if part != _WORKTREE_COMPONENT or index + 1 >= len(parts):
            continue
        component = parts[index + 1]
        name, _, digest = component.rpartition("-")
        shaped = len(digest) == 12 and all(c in "0123456789abcdef" for c in digest)
        if name and shaped:
            return name
        return component
    return None


def resolve_project(directory: Path) -> str | None:
    """Resolve the mounted project a working directory belongs to.

    A directory inside a registered repository's tree maps to that project
    directly, and the longest matching root wins so a checkout nested inside
    another resolves to the narrower mount. A session worktree of a registered
    project resolves through its path name as well, because the sessions that
    most need the checklist work in one.
    """
    cwd = directory.expanduser().resolve()
    best: tuple[int, str] | None = None
    for project, docs in sorted(_mounts().items()):
        root = docs.parent
        if len(root.parts) > len(cwd.parts):
            continue
        if cwd.parts[: len(root.parts)] == root.parts:
            score = len(root.parts)
            if best is None or score > best[0]:
                best = (score, project)
    if best is not None:
        return best[1]

    repository = _repository_named_by_worktree(cwd)
    if repository is None:
        return None
    for project, docs in sorted(_mounts().items()):
        if docs.parent.name == repository:
            return project
    return None


def _parent_of(pid: int) -> int | None:
    """The parent pid of one process, or None when it is gone or unreadable."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except (OSError, ValueError):
        return None
    try:
        tail = text.rsplit(")", 1)[1].split()
        return int(tail[1])
    except (IndexError, ValueError):
        return None


def _command_line(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except (OSError, ValueError):
        return ""
    return raw.replace(b"\0", b" ").decode(errors="replace").strip()


def _ancestor_pids(*, limit: int = _OWNERSHIP_DEPTH) -> list[int]:
    """This process's ancestors, nearest first, stopping before pid 1."""
    chain: list[int] = []
    pid = os.getppid()
    while pid > 1 and len(chain) < limit:
        chain.append(pid)
        parent = _parent_of(pid)
        if parent is None or parent == pid:
            break
        pid = parent
    return chain


def _claude_pid() -> int | None:
    """The harness process this hook runs under, or None.

    The harness exports its own pid into every child, hooks included. The
    fallback names the nearest ancestor whose executable is ``claude`` for the
    harness versions that do not, and the reading comes up empty rather than
    guessing when neither is available.
    """
    try:
        exported = int(os.environ.get("CLAUDE_PID") or "")
    except ValueError:
        exported = 0
    if exported > 1:
        return exported
    for pid in _ancestor_pids():
        command = _command_line(pid)
        if command and Path(command.split(" ", 1)[0]).name == "claude":
            return pid
    return None


def _live_session_host_record() -> tuple[Mapping[str, Any], int] | None:
    """The running host record for this hook's harness, and its pid.

    The host's state-directory override takes precedence over the crew home.
    The record is returned whole so a reader can tell what the host is doing —
    whether it holds a follower for this session, or waits for a dispatch —
    rather than only that it is alive.
    """
    owner_pid = _claude_pid()
    if owner_pid is None:
        return None
    module = snapshot_module()
    owner_start = module.process_start_time(owner_pid)
    if not owner_start:
        return None
    override = os.environ.get(_SESSION_HOST_STATE_DIR_ENV)
    directory = Path(override) if override else module.crew_home() / "session-hosts"
    path = directory / f"{owner_pid}-{owner_start}.json"
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("owner") != {
        "pid": owner_pid,
        "start_time": owner_start,
    }:
        return None
    host_pid = record.get("pid")
    if isinstance(host_pid, bool) or not isinstance(host_pid, int):
        return None
    if not module._process_is_running(host_pid):
        return None
    return record, host_pid


def _live_session_host_pid() -> int | None:
    """The running host recorded for this hook's harness process, if any."""
    found = _live_session_host_record()
    return None if found is None else found[1]


def _host_follows(record: Mapping[str, Any], *, project: str, session: str) -> bool:
    """Whether the host holds a live follower for this session's pair."""
    children = record.get("children")
    if not isinstance(children, list):
        return False
    for child in children:
        if not isinstance(child, Mapping):
            continue
        if (
            str(child.get("project") or "") == project
            and str(child.get("session") or "") == session
            and child.get("pid") is not None
        ):
            return True
    return False


def session_host_note(*, project: str, session: str) -> str:
    """The header note a live host earns when it is not delivering this session.

    A host that holds no follower is not news a coordinator must act on — the
    host re-arms one with the session's next dispatch — but naming it is what
    stops the session arming a second follower by hand, the duplicate the
    one-follower rule forbids. A host already delivering a follower for the
    pair needs no note.
    """
    found = _live_session_host_record()
    if found is None:
        return ""
    record, host_pid = found
    if _host_follows(record, project=project, session=session):
        return ""
    if record.get("waiting_for_dispatch"):
        waiting = "and is waiting for a dispatch to re-arm one"
    else:
        waiting = "and re-arms one with the session's next dispatch"
    return (
        f"your session host (pid {host_pid}) is live, holds no follower for "
        f"this session, {waiting}"
    )


def _descends_from(pid: int | None, ancestor: int | None) -> bool:
    """Whether one process's ancestry reaches another, itself included."""
    if pid is None or ancestor is None or ancestor <= 1:
        return False
    current = pid
    for _ in range(_OWNERSHIP_DEPTH):
        if current == ancestor:
            return True
        if current <= 1:
            return False
        parent = _parent_of(current)
        if parent is None or parent == current:
            return False
        current = parent
    return False


def _session_from_followers(
    project: str, *, harness_session: str, claude_pid: int | None
) -> str | None:
    """The crew session this harness session coordinates under, or None.

    A follower registration names the crew session; the registration is this
    session's when the harness session id is that name, or when the process
    that armed the follower descends from this harness's process. A released
    registration still counts as this session's: the name it registered under
    is the identity the session used, and whether delivery is live is the
    follower's own reported state, not this hook's question.

    The harness session's own registration wins over descent. A host can hold
    another session's follower, whose arming process still descends from this
    harness, so reading descent first would adopt that other session whenever
    its registration sorts earlier. Descent is the fallback for a harness
    session that names no registration of its own.
    """
    module = snapshot_module()

    registrations: list[tuple[str, Any]] = []
    for row in module.read_followers(project):
        record = row.get("session")
        if not isinstance(record, str) or not record:
            continue
        registrations.append((record, row.get("follower") or {}))

    if harness_session:
        for record, _ in registrations:
            if record == harness_session:
                return record

    for record, follower_record in registrations:
        if not isinstance(follower_record, dict):
            continue
        try:
            owner_pid = int(follower_record.get("parent_pid") or 0)
        except (TypeError, ValueError):
            continue
        if _descends_from(owner_pid, claude_pid):
            return record
    return None


def _format_age(seconds: int) -> str:
    remaining = max(0, int(seconds))
    days, remaining = divmod(remaining, 86_400)
    hours, remaining = divmod(remaining, 3_600)
    minutes, secs = divmod(remaining, 60)
    if days:
        return f"{days}d{hours}h"
    if hours:
        return f"{hours}h{minutes}m"
    if minutes:
        return f"{minutes}m{secs}s"
    return f"{secs}s"


# What the prompt mode last injected, per session, is the set of duties — not
# their text. A line that changed only its age says the same thing as before,
# and a mode that repeats it every turn is one a reader skips, which is the
# failure the injection exists to prevent. The file sits beside the session's
# follower registration, so the record of what this coordinator was told lives
# with the record of the session itself.
_DIGEST_SUFFIX = ".obligations"
# The stop mode's own record of the duty set it last refused a turn over. The
# prompt record cannot serve it: the prompt path injects the very list a stop
# that follows it reads, so a stop compared against that record would be let
# through after every injection, and a stop allowed over outstanding work is
# the forgetting this hook exists to prevent.
_STOP_DIGEST_SUFFIX = ".obligations-stop"


def digest_path(project: str, session: str) -> Path:
    """The file holding the duty set one session was last injected with."""
    lock = snapshot_module().follower_lock_path(project, session)
    return lock.with_suffix(_DIGEST_SUFFIX)


def stop_digest_path(project: str, session: str) -> Path:
    """The file holding the duty set the stop mode last blocked a turn over."""
    lock = snapshot_module().follower_lock_path(project, session)
    return lock.with_suffix(_STOP_DIGEST_SUFFIX)


def duty_digest(
    items: Sequence[Mapping[str, Any]],
    *,
    reloading: bool = False,
    model_notices: int = 0,
    limit_resets: Sequence[str] = (),
    reading: str = "",
) -> str:
    """A digest over duty identities and their projects, tagged with what else spoke.

    The pairs alone would silence a reloading producer's list, because it is
    the same list the session was already shown. The tag makes entering a
    reload and coming back from one each read as the change they are, while
    two turns inside one reload, and two ordinary turns, stay equal. The
    unacknowledged-notice count is carried too, so a notice appearing or being
    acknowledged while the duty set stands still is still spoken once. The ids
    of the limit resets the session is told of are carried for the same reason:
    a reset arriving while the duty set stands still is news, and a reset that
    ages past the horizon is news because it stops being said.

    ``reading`` tags a prompt answered by something other than a duty list — a
    not-fresh reason — so a repeated reason stays quiet while a different one
    speaks, and a reset arriving underneath it still speaks.
    """
    pairs = sorted(
        (
            str(item.get("project") or ""),
            str(item.get("kind") or ""),
            str(item.get("run_id") or ""),
        )
        for item in items
    )
    body = "\n".join(
        f"{project}\t{kind}\t{run_id}" if project else f"{kind}\t{run_id}"
        for project, kind, run_id in pairs
    )
    if reloading:
        body = f"reloading\n{body}"
    if model_notices:
        body = f"{body}\nmodels\t{model_notices}"
    if reading:
        body = f"{body}\nreading\t{reading}"
    if limit_resets:
        body = f"{body}\nresets\t" + ",".join(sorted(str(one) for one in limit_resets))
    return hashlib.sha256(body.encode()).hexdigest()


def _read_digest(path: Path) -> str:
    """The digest last injected, or empty when there is none to read."""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def local_lane(project: str) -> str:
    """The backend this host's local lane resolves to, or empty when none is."""
    try:
        from reckon import flight

        resolved = flight.resolve(project=project)
    except Exception:  # noqa: BLE001 - an unreadable config leaves the command alone
        return ""
    return str((resolved.config or {}).get("local_backend") or "").strip()


# The ``crew`` subcommands that launch new work. A remedy naming one of these
# routes something new — a review, a node — and so leaves the lane to the
# picker; every other composed command continues the run it already names.
_NEW_WORK_SUBCOMMANDS = frozenset({"dispatch", "review", "shadow"})


def _dispatches_new_work(tokens: Sequence[str]) -> bool:
    """True when a composed command launches new work rather than continuing a run."""
    return any(token in _NEW_WORK_SUBCOMMANDS for token in tokens)


def _without_lane(tokens: Sequence[str]) -> list[str]:
    """The same command with every lane flag removed, so the picker routes it."""
    kept: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--local":
            index += 1
            continue
        if token == "--backend":
            index += 2
            continue
        if token.startswith("--backend="):
            index += 1
            continue
        kept.append(token)
        index += 1
    return kept


def follow_local_lane(command: str, *, project: str) -> str:
    """Leave a printed new-work remedy's lane to the picker; keep a run's own.

    A command the hook prints is one a coordinator may retype, so it edits the
    lane a composed remedy names. A remedy that dispatches new work — a review,
    a new node — names no lane, so the picker chooses one or holds, and a lane a
    caller names stays the caller's to name. A remedy that continues an existing
    run — a resume, a redispatch, a repair of that run — keeps the lane that run
    was carried on, because the run's own session and state live there and a
    continuation answered on another lane is a continuation the run never sees.
    """
    if not command:
        return command
    try:
        tokens = shlex.split(command)
    except ValueError:
        return command
    if not _dispatches_new_work(tokens):
        return command
    rewritten = _without_lane(tokens)
    if rewritten == tokens:
        return command
    return " ".join(shlex.quote(part) for part in rewritten)


# Only housekeeping is collapsed. A worktree-held item's remedy is a single
# repository-wide command that answers for every tree it reaches, so a fleet of
# them is one piece of work. Every actionable kind keeps a line per run: two
# completed review runs share the same promotion sentence, which names no run,
# and reading one run's review is not the same work as reading another's.
_COLLAPSIBLE_KINDS = frozenset({"worktree-held"})


def pending_model_notices() -> int:
    """How many model notices await acknowledgement, from the snapshot alone.

    The hook reads the catalogue's published snapshot and never fetches: it
    counts the notices the producer already recorded and left unacknowledged,
    through the snapshot reader's single definition of "unacknowledged". An
    absent or unreadable snapshot counts nothing.
    """
    module = snapshot_module()
    return len(
        module.unacknowledged_model_notices(module.read_model_catalogue_snapshot())
    )


def model_notice_line(count: int) -> str:
    """One line naming the unacknowledged notices and the view that lists them."""
    plural = "" if count == 1 else "s"
    return (
        f"- [model-notice] {count} unacknowledged model notice{plural}: "
        'run `crew(view="models")`'
    )


# How far back the prompt reads limit resets, in seconds. It matches the horizon
# a re-armed producer announces by, so a session without a pane learns of
# exactly the resets a pane would still draw. Exercised through an override by
# the gate's negative control, which drops the horizon: the older event is then
# named too, so the line is shown to be bounded by it rather than by the store's
# contents.
LIMIT_RESET_HORIZON_SECONDS = 3_600.0
LIMIT_RESET_HORIZON_ENV = "RECKON_LIMIT_RESET_HORIZON_SECONDS"

#: The closing clause a reset line carries. A reset is not work to clear: it is
#: permission to carry on, which is why the line is rendered beside the duty
#: list rather than as a duty item.
LIMIT_RESET_INSTRUCTION = "sessions stopped at the usage limit can continue"


def limit_reset_horizon_seconds() -> float:
    """The reset horizon in seconds, honouring the test override."""
    from reckon.env_duration import read_duration_override

    return read_duration_override(
        LIMIT_RESET_HORIZON_ENV, LIMIT_RESET_HORIZON_SECONDS, 0, False
    )


def budget_reset_store_path() -> Path:
    """The banked-reset store the announcement is written to."""
    return snapshot_module().crew_home() / "budget-resets.json"


def _instant(value: Any) -> datetime | None:
    """One stored UTC instant, or None when it cannot be read."""
    from reckon._timestamps import parse_utc

    return parse_utc(str(value or ""))


def limit_reset_events(
    session: str | None, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """The recent limit resets that apply to one session, newest first.

    The store is read here rather than through the module that owns it, for the
    same reason :func:`pending_model_notices` reads the catalogue's own
    snapshot: the line must show even when the obligations snapshot is absent,
    and reaching ``reckon.crew.budget_reset`` would import the crew facade and
    every derivation module with it, which is the cost this hook exists to keep
    off a turn's opening. The reading therefore mirrors the owner's
    :func:`reckon.crew.budget_reset.recent_resets` exactly — an event older than
    the horizon is not due, a session sees every global event and only the ones
    scoped to itself, and the newest comes first — and a test pins the two
    together so they cannot drift.

    ``None`` asks for every event, which a sweep wants; naming a session selects
    what applies to it.
    """
    moment = now or datetime.now(tz=UTC)
    floor = moment - _datetime.timedelta(seconds=limit_reset_horizon_seconds())
    try:
        document = json.loads(budget_reset_store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    groups = document.get("groups") if isinstance(document, dict) else None
    if not isinstance(groups, dict):
        return []
    rows: list[dict[str, Any]] = []
    for group, found in groups.items():
        if not isinstance(found, Mapping):
            continue
        events = found.get("events")
        if not isinstance(events, list):
            continue
        for event in events:
            if not isinstance(event, Mapping):
                continue
            stamp = _instant(event.get("detected_at"))
            if stamp is None or stamp < floor:
                continue
            owner = event.get("session")
            if session is not None and owner and owner != session:
                continue
            row = {**event, "group": str(group)}
            if not row.get("id"):
                row["id"] = f"reset-{group}-{stamp.strftime('%Y%m%dT%H%M%SZ')}"
            rows.append(row)
    rows.sort(key=lambda row: (_instant(row["detected_at"]), str(row.get("id"))))
    rows.reverse()
    return rows


def limit_reset_line(event: Mapping[str, Any]) -> str:
    """One reset as the single line a prompt is told.

    It names the group and clock the reset belongs to, the instant it is for in
    UTC, and who announced it and why — or, for an event the window readings
    detected, that it was detected rather than announced. The closing clause is
    what a session stopped at the limit acts on.
    """
    group = str(event.get("group") or "")
    clock = str(event.get("clock") or "").strip() or "seven_day"
    where = f" ({group}, {clock})" if group else f" ({clock})"
    stamp = _instant(event.get("detected_at"))
    at = stamp.strftime("%H:%M") if stamp is not None else "an unreadable instant"
    if str(event.get("kind") or "") == "consumed":
        provenance = "detected from the window readings"
    else:
        provenance = (
            f"announced by {event.get('by') or 'unknown'}: "
            f"{event.get('reason') or 'marked used'}"
        )
    return (
        f"- [limit-reset] usage limit reset{where} at {at} UTC, "
        f"{provenance}; {LIMIT_RESET_INSTRUCTION}"
    )


def _row_is_actionable(item: Mapping[str, Any]) -> bool:
    """Whether the coordinator can do anything about this duty right now.

    The decision is read from the duty's own fields, never from its text: a
    kind no coordinator shortens is never actionable, and a review the reflex
    owns is actionable only once it has stood past the window that reflex
    promises, because until then acting on it duplicates a dispatch already
    under way. A reflex-owned row carrying no window says nothing about how
    long the wait lasts, so it is printed rather than hidden.
    """
    kind = str(item.get("kind") or "")
    if kind in _NON_BLOCKING_KINDS:
        return False
    if str(item.get("review_owner") or "") != "reflex":
        return True
    window = item.get("reflex_window_seconds")
    if not isinstance(window, (int, float)) or isinstance(window, bool):
        return True
    age = item.get("age_seconds")
    if not isinstance(age, (int, float)) or isinstance(age, bool):
        age = 0
    return age >= window


def _row_is_printed(item: Mapping[str, Any]) -> bool:
    """Whether the checklist names the row rather than counting it.

    A row a coordinator can act on is printed in full, and so is a wait whose
    row is the only place its subject is named: the collapsed line keeps a
    fleet's worth of identical housekeeping off the checklist, and a count says
    enough where every member is interchangeable. A skipped record's path is
    not interchangeable with another's, so it keeps its own line. The stop
    verdict never reads this: what holds a turn open is decided by
    :func:`_row_is_actionable` alone.
    """
    kind = str(item.get("kind") or "")
    return _row_is_actionable(item) or kind in _NAMED_WAIT_KINDS


def _collapsed_line(items: Sequence[Mapping[str, Any]]) -> str:
    """One line summarising the duties no coordinator action can shorten.

    The rows are counted by kind with the oldest age in each, which is what
    tells a reader whether a wait is normal or has stopped moving, without
    reprinting commands that nobody at this session can run.
    """
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for item in items:
        groups.setdefault(str(item.get("kind") or "?"), []).append(item)
    parts = [
        f"{kind} {len(members)} "
        f"(oldest {_format_age(max(int(m.get('age_seconds') or 0) for m in members))})"
        for kind, members in sorted(groups.items())
    ]
    return f"- [{len(items)} waiting, no action shortens them] " + ", ".join(parts)


def _work_lines(items: Sequence[Mapping[str, Any]]) -> list[str]:
    """One counted line per shared remedy, and one line per run for the rest.

    Items of a collapsible kind sharing a next command collapse into one line
    carrying the count, the oldest age and the command once; the collapse is
    what keeps a fleet's worth of identical housekeeping from pushing the
    actionable items off the checklist. Every other item keeps its own line
    naming its run and its own age, however its command happens to read.
    """
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for item in items:
        if str(item.get("kind") or "") not in _COLLAPSIBLE_KINDS:
            continue
        key = (str(item.get("kind") or ""), str(item.get("next_command") or ""))
        grouped.setdefault(key, []).append(item)
    collapsed = {key: members for key, members in grouped.items() if len(members) > 1}
    lines: list[str] = []
    emitted: set[tuple[str, str]] = set()
    for item in items:
        key = (str(item.get("kind") or ""), str(item.get("next_command") or ""))
        members = collapsed.get(key)
        if members is not None:
            if key in emitted:
                continue
            emitted.add(key)
            oldest = max(int(member.get("age_seconds") or 0) for member in members)
            lines.append(
                f"- [{key[0] or '?'}] {len(members)} items "
                f"(oldest {_format_age(oldest)} old): {key[1]}"
            )
            continue
        name = str(item.get("node") or item.get("run_id") or "?")
        cause = ""
        if str(item.get("kind") or "") == _LAUNCH_FAILED_DUTY_KIND:
            reason = str(item.get("reason") or "").strip()
            cause = f" -- {reason}" if reason else ""
        lines.append(
            f"- [{item.get('kind') or '?'}] {item.get('run_id') or '?'} "
            f"({name}, {_format_age(int(item.get('age_seconds') or 0))} old): "
            f"{item.get('next_command') or ''}{cause}"
        )
    return lines


def format_checklist(
    payload: dict[str, Any],
    *,
    note: str = "",
    limit_resets: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """Render one obligations payload as the checklist the hook emits.

    ``note`` is the state the list is shown under, placed in the header before
    the counts: a reload shows the last snapshot's list with the words
    ``producer reloading`` and its age there, in place of any remedy.

    The limit resets due to this session ride beside the list rather than in it,
    the way an unacknowledged model notice does, because a reset asks a session
    to continue rather than to clear anything. ``limit_resets`` is the caller's
    own read of them; a caller that passes none has the store read here.
    """
    items = list(payload.get("obligations") or ())
    summary = payload.get("summary") or {}
    project = str(payload.get("project") or "")
    session = str(payload.get("session") or "")
    retained = payload.get("stale")
    if isinstance(retained, Mapping):
        age = retained.get("age_seconds")
        age_note = (
            f"{_format_age(int(age))} old"
            if isinstance(age, (int, float)) and age >= 0
            else "age unavailable"
        )
        retained_note = f"retained answer, stale {age_note}"
        note = f"{note}; {retained_note}" if note else retained_note
    # The header counts the rows this render is about to print. The payload's
    # own summary figure is a derivation's count for a list a recheck may have
    # cut down since, and a figure that disagrees with the rows beneath it
    # tells a coordinator that work is missing from a list that is complete.
    count = len(items)
    header = (
        f"reckon obligations for session {session} (project {project}): "
        f"{note + '; ' if note else ''}"
        f"{count} outstanding"
    )
    # An empty list has no oldest item, and the age such a payload carries is
    # the snapshot's own age rather than any duty's, so naming it would invent
    # a figure no duty supports.
    if items:
        header += f", oldest {_format_age(int(summary.get('oldest_age_seconds') or 0))}"
    actionable = [item for item in items if _row_is_actionable(item)]
    printed = [item for item in items if _row_is_printed(item)]
    waiting = [item for item in items if not _row_is_printed(item)]
    lines = [header]
    projects = payload.get("projects")
    if projects:
        for named_project in projects:
            local_printed = [
                row for row in printed if row.get("project") == named_project
            ]
            local_waiting = [
                row for row in waiting if row.get("project") == named_project
            ]
            work = _work_lines(local_printed)
            if local_waiting:
                work.append(_collapsed_line(local_waiting))
            lines.extend(
                line.replace("- ", f"- [project {named_project}] ", 1) for line in work
            )
    else:
        lines.extend(_work_lines(printed))
    if waiting and not projects:
        # The waits a coordinator cannot shorten are the bulk of a fleet's
        # list and the same rows turn after turn, so they are counted rather
        # than reprinted: what a reader needs from them is the kind and how
        # long each has stood, not the command none of them can run.
        lines.append(_collapsed_line(waiting))
    for item in payload.get("acknowledged") or ():
        condition = item.get("until_condition") or {}
        ending = f" or {condition['condition']}" if condition else ""
        project_label = f"[project {item.get('project')}] " if projects else ""
        lines.append(
            f"- {project_label}[acknowledged] {item.get('run_id')}: {item.get('reason')}; "
            f"until {item.get('until')}{ending}"
        )
    pending = pending_model_notices()
    if pending:
        lines.append(model_notice_line(pending))
    resets = limit_reset_events(session) if limit_resets is None else list(limit_resets)
    lines.extend(limit_reset_line(event) for event in resets)
    # The trailer is the instruction to work the list, so it is printed only
    # when the list holds a duty a coordinator can act on, and its figure is
    # the number of obligations the render lists. A session read "unreconciled
    # runs: 3; work the list to empty before ending the turn" beside an empty
    # list because the figure counted runs the closure calls unreconciled --
    # two in-flight workers and one request awaiting an upstream section --
    # none of which is a duty: a run in flight is work already moving, and a
    # request waiting upstream starts by itself when its last ref lands. The
    # same trailer over a waiting-only list asks for work nobody at this
    # session can do.
    if actionable:
        lines.append(
            f"unreconciled runs: {count}; work the list to empty "
            "before ending the turn."
        )
    lines.append(AUTHORITY_LINE)
    return "\n".join(lines)


def locate_session(payload: dict[str, Any]) -> tuple[str, str] | None:
    """Resolve the crew identity, preferring an exact registration in any mount.

    Process descent is a fallback only after checking the harness name across
    the mounts: a host can also deliver a different session's follower.
    """
    cwd = Path(
        str(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    )
    project = resolve_project(cwd)
    if project is None:
        return None
    harness_session = str(payload.get("session_id") or "")
    if harness_session:
        for name in (project, *sorted(set(_mounts()) - {project})):
            if (
                _session_from_followers(
                    name, harness_session=harness_session, claude_pid=None
                )
                is not None
            ):
                return name, harness_session
    session = _session_from_followers(
        project, harness_session="", claude_pid=_claude_pid()
    )
    return (project, session) if session is not None else None


def locate_sessions(payload: dict[str, Any]) -> list[tuple[str, str]]:
    """The session's registrations in every mounted project, in stable order.

    Resolve the identity once, then add projects only by that same crew name.
    Sorting makes the digest home independent of the current checkout.
    """
    located = locate_session(payload)
    if located is None:
        return []
    project, session = located
    module = snapshot_module()
    projects = {project}
    for name in set(_mounts()) - projects:
        if any(row.get("session") == session for row in module.read_followers(name)):
            projects.add(name)
    return [(name, session) for name in sorted(projects)]


def follow_each_local_lane(
    obligations: dict[str, Any], *, project: str
) -> dict[str, Any]:
    """Leave each item's printed command the lane its own remedy calls for."""
    for item in obligations.get("obligations") or ():
        if isinstance(item, dict):
            item["next_command"] = follow_local_lane(
                str(item.get("next_command") or ""), project=project
            )
    return obligations


# A producer's lease is renewed by the seat when it claims and by every live
# follower on its wait pass, so a renewal instant inside one lease interval is
# the seat's liveness as a reader can see it without probing a process. Mirrors
# the watcher's own default and environment override -- its module is not
# imported on this path -- so a test asserts the two figures agree.
PRODUCER_LEASE_SECONDS = 600.0
PRODUCER_LEASE_ENV = "RECKON_PRODUCER_LEASE_SECONDS"


def producer_lease_seconds() -> float:
    """The producer's lease interval in seconds, honouring the override."""
    from reckon.env_duration import read_duration_override

    return read_duration_override(PRODUCER_LEASE_ENV, PRODUCER_LEASE_SECONDS, 0, False)


def producer_lease_path(project: str) -> Path:
    """The lease registration one project's producer renews.

    The name mirrors the seat lock's own derivation -- readable stem plus a
    digest of the name -- so this reader looks for exactly the file the
    producer writes beside the seat record the reload reading already consults.
    A test pins it against the writer's own path so the two cannot drift.
    """
    readable = re.sub(r"[^A-Za-z0-9._-]", "-", project).strip("-") or "project"
    digest = hashlib.sha256(project.encode()).hexdigest()[:12]
    return (
        snapshot_module().crew_home()
        / "watch"
        / f"{readable}-{digest}.lock.registration"
    )


def producer_lease_is_live(project: str, *, now: float | None = None) -> bool:
    """Whether the lease record says a producer still stands behind the seat.

    A renewal inside one lease interval means the seat is held: the record is
    rewritten as the seat is claimed and on every live follower's wait pass,
    and it is the same record the producer's identity is published from. A
    missing or unreadable record, or one whose renewal has fallen a full
    interval behind, answers no -- the reader then keeps the command that can
    (re)arm the seat rather than telling a coordinator to arm a follower
    against no producer.
    """
    try:
        record = json.loads(
            producer_lease_path(project).read_text(encoding="utf-8") or "{}"
        )
    except (OSError, ValueError):
        return False
    if not isinstance(record, dict):
        return False
    renewed = record.get("lease_renewed_at")
    if isinstance(renewed, bool) or not isinstance(renewed, (int, float)):
        return False
    moment = time.time() if now is None else now
    return (moment - float(renewed)) < producer_lease_seconds()


def producer_seat_holder(project: str) -> tuple[int | None, str]:
    """The pid and host the seat's registration records, where it records them.

    A stale snapshot is a reading of the seat holder's own write, so naming who
    holds the seat is what tells a coordinator whether the staleness is its own
    or another process's. A record that is missing or unreadable answers with no
    holder rather than a guess, and the line then says only what it knows.
    """
    try:
        record = json.loads(
            producer_lease_path(project).read_text(encoding="utf-8") or "{}"
        )
    except (OSError, ValueError):
        return None, ""
    if not isinstance(record, dict):
        return None, ""
    pid = record.get("pid")
    host = record.get("host")
    named_pid = (
        pid if not isinstance(pid, bool) and isinstance(pid, int) and pid > 0 else None
    )
    return named_pid, str(host) if isinstance(host, str) else ""


# A pointer in one of these phases records a run that has ended; a pointer in
# the launch-failed phase records a run that never reached a worker. Neither is
# work a session still holds, and the fleet's population rule excludes both
# (``live_work_populations`` in ``reckon/crew/station_subscriber.py``, the one
# statement of which pointers a pane must be shown). That rule cannot be
# imported on this path: the module costs about a second and loads 525 modules,
# ``reckon.ledger`` and ``reckon._plan_html`` among them, which is the
# derivation cost the prompt hook exists to avoid and what
# ``tests/test_obligations_hook_reads_the_snapshot.py`` forbids. So the two
# exclusions are stated here for the one question this hook asks -- does this
# session hold unsettled work -- and that question is narrower than the pane
# population: a settled run is not a session's outstanding work, whether or not
# a pane would still draw its row.
_ENDED_POINTER_PHASES = frozenset({"complete", "failed", "stopped", "interrupted"})
_NEVER_LAUNCHED_POINTER_PHASE = "launch-failed"


def _pointer_owes_its_session(document: Mapping[str, Any]) -> bool:
    """Whether an ended pointer still records work nobody has settled.

    The same two facts the population rule reads from a terminal pointer: a
    completed run carrying its delivery manifest still owes a promotion, and a
    review dispatch that was not withdrawn still owes a review. A pointer with
    neither is settled.
    """
    if document.get("promoted_revision"):
        return False
    if str(document.get("phase") or "") == "complete" and document.get("manifest_path"):
        return True
    return any(
        isinstance(entry, Mapping)
        and str(entry.get("status") or "") not in ("", "withdrawn")
        for entry in (
            document.get("review_dispatch"),
            document.get("figure_review_dispatch"),
        )
    )


def session_holds_live_work(project: str, session: str) -> bool:
    """Whether a pointer records unsettled work this session is answerable for.

    Read from the pointers themselves rather than from a derivation: the cost is
    one directory walk and one small JSON read per pointer, on the path where no
    snapshot answers the turn. A pointer whose owner cannot be read is not
    evidence that the session is idle, so an unreadable or malformed document
    counts as work and the reading is kept.
    """
    directory = snapshot_module().crew_home() / "live"
    if not directory.is_dir():
        return False
    for path in directory.glob("*.json"):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        if not isinstance(document, Mapping):
            return True
        phase = str(document.get("phase") or "")
        if phase == _NEVER_LAUNCHED_POINTER_PHASE:
            continue
        if phase in _ENDED_POINTER_PHASES and not _pointer_owes_its_session(document):
            continue
        if str(document.get("project") or "") != project:
            continue
        if str(document.get("session") or "") == session:
            return True
    return False


def not_fresh_line(
    state: str,
    *,
    project: str,
    session: str,
    document: Mapping[str, Any] | None,
    foreign_host: str | None = None,
) -> str:
    """One line naming why the session's snapshot is not fresh, and the remedy.

    Each of the five not-fresh states is said in its own words a coordinator
    reads at the open of a turn: no producer, no follower for a session beside a
    producer seated on another host, a producer running older code than the
    checkout, a stopped follower behind an aged snapshot, or the age of a
    snapshot. A no-follower reading -- this session has
    no snapshot at all while the project's seat names a live producer elsewhere,
    because a session's snapshot is refreshed only while that session has a live
    follower -- names the host the seat is on and is answered with the follower
    arming, which is the command that can register this session and start its
    lease; the seat command would change nothing on this host. A stale snapshot
    beside a live producer lease earns the same follower arming, for the same
    reason. When this session's host is running, the host instead re-arms the
    follower with the next dispatch; a manual arming would duplicate it.
    Every other reading, including a stale snapshot whose lease has
    lapsed, keeps the command that publishes a snapshot again. A caller that
    routes a live stale producer through the reload reading never reaches this
    line for it, and a direct caller gets the state it asked about rather than
    the no-producer sentence.
    """
    module = snapshot_module()
    if state == module.STALE_CODE:
        reason = "the producer is running older code than the checkout"
    elif state == module.STALE_SNAPSHOT:
        age = module.snapshot_age_seconds(document)
        reason = (
            "the snapshot is stamped with no readable age"
            if age is None
            else f"the snapshot is {age}s old"
        )
        holder_pid, holder_host = producer_seat_holder(project)
        if holder_pid is not None or holder_host:
            holder = f"pid {holder_pid}" if holder_pid is not None else "no pid"
            if holder_host:
                holder = f"{holder} on {holder_host}"
            wrote = "at an unrecorded time" if age is None else f"{age}s ago"
            reason = f"{reason}; the seat holder ({holder}) last wrote it {wrote}"
    elif state == module.FOLLOWER_RELEASED:
        age = module.snapshot_age_seconds(document)
        published = "with no readable age" if age is None else f"{age}s ago"
        reason = (
            "this session's follower has stopped, and its obligations were "
            f"last published {published}"
        )
    elif state == module.NO_FOLLOWER:
        host = (
            module.live_foreign_seat_host(project)
            if foreign_host is None
            else foreign_host
        )
        reason = (
            f"the seat is held on {host}, whose producer has published no "
            "snapshot for this session"
        )
    else:
        reason = "no producer"
    live_lease = state == module.STALE_SNAPSHOT and producer_lease_is_live(project)
    # A live host owns this session's follower whatever the reading says: the
    # host re-arms the follower with the next dispatch and a manual arming
    # would duplicate it.
    host_pid = _live_session_host_pid()
    if host_pid is not None:
        remedy = (
            f"a live session host (pid {host_pid}) re-arms this session's "
            "follower with the session's next dispatch, so arm no follower "
            "by hand"
        )
    elif live_lease:
        remedy = (
            "the producer is live, so run "
            f"`reckon crew follow --project {project} --session {session}` "
            "to arm this session's follower"
        )
    elif state in (module.NO_FOLLOWER, module.FOLLOWER_RELEASED):
        remedy = (
            "run "
            f"`reckon crew follow --project {project} --session {session}` "
            f"to arm this session's follower"
        )
    else:
        remedy = f"run `reckon crew watch --ensure --project {project}`"
    return (
        f"reckon obligations for session {session} (project {project}) are not "
        f"current: {reason}; {remedy}"
    )


def deferred_reload_line(
    *, project: str, session: str, deferral: Mapping[str, Any]
) -> str:
    """Name the producer's recorded reason and files while it waits to reload."""
    paths = deferral.get("paths")
    named = [str(path) for path in paths if path] if isinstance(paths, list) else []
    reason = str(deferral.get("reason") or "checkout changes")
    files = ", ".join(f"`{path}`" for path in named) or "the checkout"
    return (
        f"reckon obligations for session {session} (project {project}) are not "
        f"current: the producer deferred its reload ({reason}) and is waiting "
        f"for {files} to be committed"
    )


def reloading_line(*, project: str, session: str, document: Mapping[str, Any]) -> str:
    """Name the reload from the last snapshot without offering a seat command."""
    age = snapshot_module().snapshot_age_seconds(document) or 0
    return (
        f"reckon obligations for session {session} (project {project}) are not "
        f"current: producer reloading, last snapshot {_format_age(age)} old"
    )


def stale_station_line(*, project: str, session: str, answer: Mapping[str, Any]) -> str:
    """One line naming a stale station heartbeat and how old it is.

    A quiet fleet and a stopped station look identical from the stored rows, so
    the heartbeat's age is what separates them: past the stale window the answer
    is reported with that age rather than served as current.
    """
    age = answer.get("heartbeat_age_seconds")
    module = snapshot_module()
    if age is None:
        measured = "is stamped with no readable time"
    else:
        measured = f"is {_format_age(int(age))} old"
    if answer.get("source") == "station":
        where = "the station's heartbeat"
    else:
        exported = module.station_snapshot_path(project)
        where = f"the heartbeat in the exported station snapshot `{exported}`"

    return (
        f"reckon obligations for session {session} (project {project}) are not "
        f"current: {where} {measured}, past the "
        f"{int(module.STATION_STALE_SECONDS)}s stale window; run "
        f"`reckon crew watch --ensure --project {project}` on this node"
    )


def slow_station_note(*, answer: Mapping[str, Any]) -> str:
    """The header note a live station's running tick puts on the checklist.

    A tick that outlives the stale window is not a station to restart: its beat
    is fresh, so the process is alive, and the stage it has entered is the work
    it is actually doing. Cycling it would cost the fleet the refresh in
    flight, so the note names the stage and the age and carries no remedy.
    """
    stage = str(answer.get("tick_stage") or "")
    age = answer.get("tick_age_seconds")
    measured = (
        f"its tick has run {_format_age(int(age))}"
        if age is not None
        else "its tick is running"
    )
    if stage:
        measured += f" in the {stage} stage"
    return f"the station is alive but slow: {measured}, so no restart is needed"


def inject(payload: dict[str, Any], text: str) -> None:
    """Write one prompt-mode additionalContext object, dismissing nothing."""
    event = str(payload.get("hook_event_name") or "UserPromptSubmit")
    sys.stdout.write(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": event,
                    "additionalContext": text,
                }
            }
        )
    )


def emit(mode: str, payload: dict[str, Any], obligations: dict[str, Any]) -> None:
    """Write the one JSON object the mode produces, if any."""
    checklist = format_checklist(obligations)
    if mode == "stop":
        if payload.get("stop_hook_active"):
            return
        sys.stdout.write(json.dumps({"decision": "block", "reason": checklist}))
        return
    inject(payload, checklist)


def _inject_list(
    payload: dict[str, Any],
    *,
    project: str,
    session: str,
    obligations: dict[str, Any],
    reloading: bool,
    note: str = "",
    prepared: bool = False,
    note_identity: str | None = None,
) -> None:
    """Inject a list once per change, staying silent when there is no news.

    The fresh reading and the reloading reading of the same snapshot go
    through here, so both carry the lane edit and the same change record;
    only the header's note and the tag on the recorded digest differ. An empty
    list on an ordinary turn has nothing to say -- but an empty list under a
    reload is the news that the producer is reloading, so it is spoken once
    like any other change. An empty list carrying a freshness or delivery
    note also speaks once: the note is news even when no duty can be named.
    The fresh empty turn without a note is the one change the digest
    cannot record by comparison: there is nothing to compare it with, so the
    set that was last injected has to be cleared instead. Left in place, it
    makes the same duties *returning* read as a repeat of what the session was
    already shown, and the duty that emptied and came back is never spoken
    again.
    """
    if not prepared:
        obligations = reapply_acknowledgements(obligations, project=project)
        follow_each_local_lane(obligations, project=project)
    items = obligations.get("obligations") or ()
    acknowledged = obligations.get("acknowledged") or ()
    retained = obligations.get("stale")
    retained = retained if isinstance(retained, Mapping) else None
    digest_file = digest_path(project, session)
    notices = pending_model_notices()
    resets = limit_reset_events(session)
    if (
        not items
        and not acknowledged
        and not reloading
        and not notices
        and not resets
        and retained is None
        and not note
    ):
        _clear_digest(digest_file)
        return
    reading = (
        json.dumps(
            [
                {
                    key: item.get(key)
                    for key in (
                        "run_id",
                        "kind",
                        "reason",
                        "until",
                        "until_condition",
                    )
                }
                for item in sorted(
                    acknowledged,
                    key=lambda row: (str(row.get("run_id")), str(row.get("kind"))),
                )
            ],
            sort_keys=True,
        )
        if acknowledged
        else ""
    )
    if retained is not None:
        # The answer's identity changes on entering/leaving retention, not as
        # its age grows between reads of the same still-pending refresh.
        reading += json.dumps(
            {
                "retained": {
                    key: retained.get(key) for key in ("key", "stored_at", "reason")
                }
            },
            sort_keys=True,
        )
    if note or note_identity:
        # A note naming a live host is news the duties alone cannot carry: the
        # same list under a host that has gained or lost its follower must be
        # spoken once more, or the session reads the list without the line
        # that tells it not to arm a second one.
        reading += json.dumps(
            {"note": note if note_identity is None else note_identity}, sort_keys=True
        )
    digest = duty_digest(
        [*items, *acknowledged],
        reloading=reloading,
        model_notices=notices,
        limit_resets=[str(event.get("id") or "") for event in resets],
        reading=reading,
    )
    if _read_digest(digest_file) == digest:
        return
    inject(payload, format_checklist(obligations, note=note, limit_resets=resets))
    _write_digest(digest_file, digest)


def _inject_reading(
    payload: dict[str, Any],
    *,
    project: str,
    session: str,
    line: str,
    reading: str,
) -> None:
    """Speak a not-fresh reading once per change, carrying any limit reset.

    A prompt the snapshot cannot answer is still a turn a session may be stopped
    at a limit over, so the resets due to it are said here too, beside the
    reason. The change record is the one the checklist writes: the reading's own
    tag is compared alongside the reset ids, so the same reason repeated is
    quiet, a different reason speaks, and a reset arriving underneath a reason
    already given is still the news that matters. It is written as a digest like
    any other rather than injected every turn, because a sentence repeated at
    the open of every turn is one a coordinator learns to skip.
    """
    resets = limit_reset_events(session)
    digest_file = digest_path(project, session)
    digest = duty_digest(
        (),
        reading=reading,
        limit_resets=[str(event.get("id") or "") for event in resets],
    )
    if _read_digest(digest_file) == digest:
        return
    lines = [line, *(limit_reset_line(event) for event in resets)]
    inject(payload, "\n".join(lines))
    _write_digest(digest_file, digest)


def _clear_digest(path: Path) -> None:
    """Forget what was last injected, so whatever returns next is spoken."""
    if not _read_digest(path):
        return
    _write_digest(path, "")


def _write_digest(path: Path, digest: str) -> None:
    """Record the digest last injected, tolerating an unwritable home."""
    try:
        from reckon._store import write_atomically

        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomically(path, lambda handle: handle.write(digest + "\n"), fsync=False)
    except OSError:
        pass


class _ProjectAnswer(NamedTuple):
    """One project's published duties or the reason they cannot be served."""

    obligations: dict[str, Any] | None
    note: str = ""
    reading: str = ""
    reloading: bool = False


def _project_snapshot(project: str, session: str) -> tuple[Any, Any, str, str]:
    """Read the station and snapshot with one shared freshness resolution."""
    module = snapshot_module()
    station = module.read_station_answer(project, session)
    document = None
    state, foreign_host = "", ""
    if station is None or station.get("stale"):
        document = module.read_snapshot(project, session)
        state, foreign_host = module.freshness_reading(
            document, project=project, session=session
        )
        if station is not None and station.get("source") == "snapshot":
            own_age = module.snapshot_age_seconds(document) if document else None
            if (
                state == module.FRESH
                and own_age is not None
                and own_age <= module.STATION_STALE_SECONDS
            ):
                station = None
    return station, document, state, foreign_host


def _project_answer(
    project: str, session: str, *, stop_budget: float | None = None
) -> _ProjectAnswer:
    """Serve a project's reading; only a stop may derive when it is not fresh."""
    module = snapshot_module()
    station, document, state, foreign_host = _project_snapshot(project, session)
    if stop_budget is not None and station is not None:
        retained = station["payload"].get("stale")
        if (
            isinstance(retained, Mapping)
            and float(retained.get("age_seconds") or 0)
            > module.FRESHNESS_WINDOW_SECONDS
        ):
            # A live heartbeat proves the station is running, while the duties
            # can still predate a disposition recorded during its refresh.
            derived = derive_within_budget(project, session, stop_budget)
            return _ProjectAnswer(
                derived,
                ""
                if derived is not None
                else (
                    f"reckon obligations for session {session} (project {project}) "
                    f"are not current: retained answer is {retained['age_seconds']}s "
                    "old; inline derivation exceeded the stop budget"
                ),
            )
    if station is not None and not station.get("stale"):
        note = ""
        if stop_budget is None:
            note = (
                slow_station_note(answer=station)
                if station.get("state") == module.STATION_SLOW
                else session_host_note(project=project, session=session)
            )
        return _ProjectAnswer(station["payload"], note)
    if station is not None and stop_budget is None:
        return _ProjectAnswer(
            None,
            stale_station_line(project=project, session=session, answer=station),
            "station-stale",
        )
    if state == module.FRESH:
        note = (
            session_host_note(project=project, session=session)
            if stop_budget is None
            else ""
        )
        return _ProjectAnswer(module.live_payload(document), note)
    if stop_budget is not None:
        derived = derive_within_budget(project, session, stop_budget)
        if derived is not None:
            return _ProjectAnswer(derived)
    reload_started_at, deferral = module.watch_reload_state(project)
    if deferral is not None:
        return _ProjectAnswer(
            None,
            deferred_reload_line(project=project, session=session, deferral=deferral),
            "deferred-reload",
        )
    if document is not None and module.reload_in_progress(
        document, state=state, reload_started_at=reload_started_at
    ):
        if stop_budget is not None:
            return _ProjectAnswer(
                None,
                reloading_line(project=project, session=session, document=document),
            )
        age = module.snapshot_age_seconds(document) or 0
        return _ProjectAnswer(
            module.live_payload(document),
            f"producer reloading, last snapshot {_format_age(age)} old",
            reloading=True,
        )
    if (
        stop_budget is None
        and state == module.NO_PRODUCER
        and not session_holds_live_work(project, session)
        and not limit_reset_events(session)
    ):
        return _ProjectAnswer(None)
    return _ProjectAnswer(
        None,
        not_fresh_line(
            state,
            project=project,
            session=session,
            document=document,
            foreign_host=foreign_host,
        ),
        f"not-fresh:{state}",
    )


def _combined_obligations(
    answers: Sequence[tuple[str, str, _ProjectAnswer]],
) -> dict[str, Any]:
    """Recheck each project's rows before projecting them into one answer.

    Deferrals and held-work checks are project-scoped, so they run before the
    union. Project identity is carried on every combined row, including those
    deferred, and forms part of its digest even when two projects name the
    same duty. A single-project answer retains its public format and digest.
    """
    projects = [project for project, _, _ in answers]
    combined: dict[str, Any] = {
        "project": ", ".join(projects),
        "session": answers[0][1],
        "obligations": [],
        "acknowledged": [],
    }
    for project, _, answer in answers:
        if answer.obligations is None:
            continue
        resolved = recheck_worktree_held_rows(answer.obligations, project=project)
        resolved = reapply_acknowledgements(resolved, project=project)
        follow_each_local_lane(resolved, project=project)
        if len(answers) == 1:
            return resolved
        for field in ("obligations", "acknowledged"):
            combined[field].extend(
                {**row, "project": project} for row in resolved.get(field) or ()
            )
    if len(answers) > 1:
        combined["projects"] = projects
    return _counted_payload(combined, combined["obligations"])


def _answer_note(answers: Sequence[tuple[str, str, _ProjectAnswer]]) -> str:
    """Keep the provenance of each stale, retained or reloading reading visible."""
    notes = []
    for project, _, answer in answers:
        note = answer.note
        retained = (answer.obligations or {}).get("stale")
        if len(answers) > 1 and isinstance(retained, Mapping):
            age = retained.get("age_seconds")
            measured = (
                f"{_format_age(int(age))} old" if age is not None else "age unavailable"
            )
            note = f"{note + '; ' if note else ''}retained answer, stale {measured}"
        if note:
            notes.append(f"project {project}: {note}" if len(answers) > 1 else note)
    return "; ".join(notes)


def _answer_note_identity(answers: Sequence[tuple[str, str, _ProjectAnswer]]) -> str:
    """Identify combined reading changes without counting growing ages as news."""
    states = []
    for project, _, answer in answers:
        retained = (answer.obligations or {}).get("stale")
        states.append(
            {
                "project": project,
                "reading": answer.reading
                or ("reloading" if answer.reloading else answer.note),
                "retained": (
                    {key: retained.get(key) for key in ("key", "stored_at", "reason")}
                    if isinstance(retained, Mapping)
                    else None
                ),
            }
        )
    return json.dumps(states, sort_keys=True)


def _prompt(payload: dict[str, Any]) -> int:
    """Inject the session's combined followed-project reading once per change."""
    sessions = locate_sessions(payload)
    if not sessions:
        return 0
    answers = [
        (project, session, _project_answer(project, session))
        for project, session in sessions
    ]
    project, session = sessions[0]
    note = _answer_note(answers)
    if not any(answer.obligations is not None for _, _, answer in answers):
        if note:
            _inject_reading(
                payload,
                project=project,
                session=session,
                line=note,
                reading=json.dumps([(p, a.reading) for p, _, a in answers]),
            )
        else:
            _clear_digest(digest_path(project, session))
        return 0
    _inject_list(
        payload,
        project=project,
        session=session,
        obligations=_combined_obligations(answers),
        reloading=any(answer.reloading for _, _, answer in answers),
        note=note,
        prepared=True,
        note_identity=_answer_note_identity(answers) if len(answers) > 1 else None,
    )
    return 0


# A snapshot is a reading of the fleet at one instant, and the fleet can move
# between that instant and the read: a promotion releases its run's worktree
# after a sweep has already published the row, so the checklist would offer
# housekeeping whose own remedy is refused for a run with no tree. A
# worktree-held row is therefore rechecked where it is offered, against the
# run's committed ledger record and the tree on disk, and dropped when the
# record shows the tree released or the tree is no longer a directory. The
# record is the per-run file a project's ledger writes under its own state
# directory, never the aggregate beside it, which carries every run a project
# has promoted and would cost a hook's whole budget to parse; the tree check
# costs one stat per row.
_WORKTREE_HELD_KIND = "worktree-held"

# The duties an automatic step left behind for one run: a promotion that refused
# and a station sweep that failed. Each publishes a remedy that applies to that
# run, so each is owed only while the run can still be acted on. Once the run's
# live pointer has gone and its outcome is written to the ledger, the row names
# a run that has arrived where the failure left it, and the remedy can only
# fail.
_FAILED_STEP_DUTY_KINDS = frozenset({"promotion-failed", "sweep-failed"})

# A run id is a path component when the record is resolved, so only the shape
# the ledger itself accepts is resolved at all.
_RUN_ID = re.compile(r"[A-Za-z0-9._-]+")


def _read_record(path: Path) -> Mapping[str, Any] | None:
    """One JSON object from disk, or None when it cannot stand for a record."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, Mapping) else None


def _run_ledger_record(
    project: str, run_id: str, *, docs_dir: Path | None
) -> Mapping[str, Any] | None:
    """The committed record for one run, from the project's own state.

    Only the per-run file is read. The aggregate beside it gathers every run a
    project has ever promoted and is orders of magnitude larger, so reading it
    on this path would spend a hook's whole budget on one row; a run with no
    file of its own therefore answers None, which the caller reads as no
    evidence about the tree rather than as the tree being gone.
    """
    if docs_dir is None or not _RUN_ID.fullmatch(run_id):
        return None
    return _read_record(docs_dir / "state" / project / "runs" / f"{run_id}.json")


def _recorded_tree(record: Mapping[str, Any]) -> str:
    """The worktree path a run's record names, or empty when it names none.

    The release audit's reading is the most recent path a promotion wrote, a
    retained tree is named by its retention block, and the record's own
    worktree field is the dispatcher's. The audit is read first because a
    released run's own worktree field is not carried on the committed row.
    """
    release = record.get("release")
    if isinstance(release, Mapping):
        audit = release.get("worktree_audit")
        if isinstance(audit, Mapping):
            trees = audit.get("worktrees")
            if isinstance(trees, list):
                for entry in trees:
                    if isinstance(entry, Mapping):
                        path = str(entry.get("path") or "").strip()
                        if path:
                            return path
    retention = record.get("worktree_retention")
    if isinstance(retention, Mapping):
        path = str(retention.get("worktree") or "").strip()
        if path:
            return path
    return str(record.get("worktree") or "").strip()


# A duty whose sentence quotes a fact read from another run's own pointer
# carries that fact here, with the run it belongs to. The sentence is composed
# once, when the snapshot is derived, and served for as long as that snapshot is
# read; a review that has since completed would otherwise go on being quoted as
# working for the length of a slow tick. The reader re-reads the run named and
# quotes what it finds now.
_QUOTED_RUN_FIELD = "quoted_run"

# The parenthesised phase a sentence quotes, e.g. ``(phase: working)``.
_QUOTED_PHASE = re.compile(r"\(phase: [^)]*\)")


class _UnknownFact:
    """A quoted fact the read could not answer, distinct from one it found.

    A run whose pointer is gone and a run whose pointer cannot be parsed are
    different readings: the first means the cause the sentence named has gone.
    A sentinel keeps the two apart without a second return value.
    """

    def __init__(self, name: str) -> None:
        self._name = name

    def __repr__(self) -> str:
        return self._name


_ABSENT_RUN = _UnknownFact("absent")
_UNREADABLE_RUN = _UnknownFact("unreadable")


def _served_phase(run_id: str) -> str | _UnknownFact:
    """The phase a run's own live pointer records now, read from its file.

    This runs on the prompt path, so it reads the pointer file directly rather
    than importing the crew facade: one small JSON read answers it. The pointer
    is the one place a run's own progress is written, so re-reading it is what
    makes a served sentence quote the fleet as it reads now.
    """
    path = snapshot_module().live_pointer_path(run_id)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _ABSENT_RUN
    except OSError:
        return _UNREADABLE_RUN
    try:
        document = json.loads(text)
    except ValueError:
        return _UNREADABLE_RUN
    if not isinstance(document, Mapping):
        return _UNREADABLE_RUN
    return str(document.get("phase") or "")


def _requoted(
    item: Mapping[str, Any], quoted: Mapping[str, Any], phase: str
) -> dict[str, Any]:
    """The row with its sentence quoting ``phase``, the value just read."""
    reason = _QUOTED_PHASE.sub(
        f"(phase: {phase or 'unknown'})", str(item.get("reason") or "")
    )
    return {**item, "reason": reason, _QUOTED_RUN_FIELD: {**quoted, "phase": phase}}


def _worktree_row_is_stale(
    item: Mapping[str, Any], *, project: str, docs_dir: Path | None
) -> bool:
    """Whether one worktree-held row's run no longer holds a tree."""
    run_id = str(item.get("run_id") or "").strip()
    if not run_id or docs_dir is None:
        return False
    record = _run_ledger_record(project, run_id, docs_dir=docs_dir)
    if record is None:
        return False
    release = record.get("release")
    if isinstance(release, Mapping) and release.get("worktree_released") is True:
        return True
    tree = _recorded_tree(record)
    if not tree:
        return False
    return not Path(tree).expanduser().is_dir()


def _failed_step_row_is_stale(
    item: Mapping[str, Any], *, project: str, docs_dir: Path | None
) -> bool:
    """Whether a failed step's row names a run that ended and was recorded.

    Both halves are read now, because either alone is not enough. The run must
    have released its live pointer, so nothing is still being attempted for it;
    and the ledger must already carry its own record, so an outcome exists that
    the failure belongs to. A run that never reached the ledger is not settled
    by this rule -- there the row is the only record the failure has.
    """
    run_id = str(item.get("run_id") or "").strip()
    if not run_id or docs_dir is None:
        return False
    if snapshot_module().live_pointer_path(run_id).exists():
        return False
    return _run_ledger_record(project, run_id, docs_dir=docs_dir) is not None


def _settlement_candidate(item: Any) -> bool:
    """Whether one row is one this read settles against the fleet."""
    if not isinstance(item, Mapping):
        return False
    if isinstance(item.get(_QUOTED_RUN_FIELD), Mapping):
        return True
    return str(item.get("kind") or "") in (
        {_WORKTREE_HELD_KIND} | _FAILED_STEP_DUTY_KINDS
    )


def _counted_payload(payload: dict[str, Any], kept: Sequence[Any]) -> dict[str, Any]:
    """The payload carrying ``kept`` as its duties, with the header recounted."""
    summary = payload.get("summary")
    summary = dict(summary) if isinstance(summary, Mapping) else {}
    summary["count"] = len(kept)
    summary["oldest_age_seconds"] = max(
        (
            int(item.get("age_seconds") or 0)
            for item in kept
            if isinstance(item, Mapping)
        ),
        default=0,
    )
    return {**payload, "obligations": list(kept), "summary": summary}


_DISCARD_MARKER_NAME = "discard.json"
_DISCARD_SPOOL_DIRNAME = "discards"
_RUNS_DIRNAME = "runs"
_ARCHIVE_DIRNAME = "archive"


def _discard_recorded(run_id: str) -> bool:
    """Whether a deliberate discard is recorded for this run.

    Read from the files themselves: this runs on the prompt path, which loads
    no crew module, so the crew's own reader cannot be called here. Both places
    are read, because a discard must not create a run directory and a request
    it discards may never have had one. An unreadable marker answers ``False``,
    as the crew view reads it: a departure the fleet cannot corroborate is one
    nobody recorded.

    A discarded run's directory is later retired into the archive by the
    terminal cleanup, and the marker moves with it. Both homes are read, so a
    discard stays recorded after the move rather than reading as no departure
    at all once the live directory is gone.

    The crew's reader is ``reckon.crew.promotion.discard_recorded``, and the
    three paths above are that record's layout. The test that drives both
    places asserts the crew reads each of them as a discard, so a layout change
    there fails a check rather than leaving this reader quietly answering
    ``False``.
    """
    home = snapshot_module().crew_home()
    for path in (
        home / _RUNS_DIRNAME / run_id / _DISCARD_MARKER_NAME,
        home / _ARCHIVE_DIRNAME / _RUNS_DIRNAME / run_id / _DISCARD_MARKER_NAME,
        home / _DISCARD_SPOOL_DIRNAME / f"{run_id}.json",
    ):
        try:
            if path.is_file():
                return True
        except OSError:
            continue
    return False


def _without_discarded_duties(payload: dict[str, Any]) -> dict[str, Any]:
    """The payload minus duties whose run a coordinator has already discarded.

    A discard records its departure before the run's pointer goes, so a duty
    built from a record the run left behind outlives the decision it asks for
    and prints the command the coordinator has already run. The crew view drops
    those rows in the derivation that builds it; a payload served from a
    station snapshot is built without that derivation, so the same drop runs
    here, before any other reading of the rows.
    """
    items = payload.get("obligations") or ()
    if not items:
        return payload
    discarded: dict[str, bool] = {}
    kept: list[Any] = []
    for item in items:
        run_id = str(item.get("run_id") or "") if isinstance(item, Mapping) else ""
        if run_id and _RUN_ID.fullmatch(run_id):
            if run_id not in discarded:
                discarded[run_id] = _discard_recorded(run_id)
            if discarded[run_id]:
                continue
        kept.append(item)
    if len(kept) == len(items):
        return payload
    return _counted_payload(payload, kept)


def recheck_worktree_held_rows(
    payload: dict[str, Any], *, project: str
) -> dict[str, Any]:
    """The payload minus the rows a held answer can no longer stand behind.

    Every reading of a held answer passes through here, so this is where it is
    settled against the fleet as it reads now. A row is dropped when:

    * its duty's run carries a discard marker. A published payload is built
      without the obligations derivation, so the drop the derivation applies
      before it counts its rows is applied here instead, and a coordinator who
      has already discarded a run is not shown a duty asking for it again;
    * its duty's run holds no live pointer. The pointer was there when the
      answer was computed; its removal is the run landing or ending, which no
      held answer can see until its producer ticks again (``snapshot_module``
      owns that rule, and the crew view reads it the same way);
    * its kind names state the run's current pointer has already answered -- a
      promoted run that no longer reads complete, or a stopped run resumed
      after the manifest the row was built from;
    * it is a worktree-held row whose tree the fleet has released;
    * it is a failed step's row whose run has released its live pointer and
      already has a written ledger record;
    * it quotes a fact read from another run's pointer and that run's pointer
      has gone -- the cause the sentence named has gone with it.

    A row whose sentence quotes another run's phase is left listed, but its
    sentence is rewritten to the phase read now: a review that has completed
    since the snapshot was taken then reads complete rather than the phase it
    held when the row was composed, and one still working keeps reading as it
    is. A run whose pointer exists but cannot be parsed is kept as the
    snapshot carried it, because an unreadable file is not evidence that the
    cause has gone.

    A row whose run still holds its tree is left exactly as the snapshot
    carried it; only a row whose record shows the tree released, or whose
    recorded tree is no longer a directory, is dropped, and the summary is
    recomputed so the header counts the rows actually shown. A row whose run
    record cannot be read is kept: the snapshot's own derivation is the
    evidence it was raised on, and dropping a duty on an unreadable file would
    turn a damaged ledger into a silent omission.
    """
    payload = _without_discarded_duties(
        snapshot_module().without_departed_run_duties(payload)
    )
    items = payload.get("obligations") or ()
    if not any(_settlement_candidate(item) for item in items):
        return payload
    docs_dir = _mounts().get(project)
    kept: list[Any] = []
    dropped = False
    changed = False
    for item in items:
        if isinstance(item, Mapping):
            kind = str(item.get("kind") or "")
            quoted = item.get(_QUOTED_RUN_FIELD)
            if isinstance(quoted, Mapping):
                run_id = str(quoted.get("run_id") or "")
                phase = _served_phase(run_id) if run_id else _ABSENT_RUN
                if phase is _ABSENT_RUN:
                    # The run the sentence named has gone: the cause the row was
                    # raised for is gone with it, so a row kept would name a run
                    # no reader can act on.
                    dropped = True
                    continue
                if phase is not _UNREADABLE_RUN and phase != str(
                    quoted.get("phase") or ""
                ):
                    kept.append(_requoted(item, quoted, str(phase)))
                    changed = True
                    continue
                kept.append(item)
                continue
            if kind == _WORKTREE_HELD_KIND and _worktree_row_is_stale(
                item, project=project, docs_dir=docs_dir
            ):
                dropped = True
                continue
            if kind in _FAILED_STEP_DUTY_KINDS and _failed_step_row_is_stale(
                item, project=project, docs_dir=docs_dir
            ):
                dropped = True
                continue
        kept.append(item)
    if not dropped and not changed:
        return payload
    return _counted_payload(payload, kept)


def reapply_acknowledgements(
    payload: dict[str, Any], *, project: str
) -> dict[str, Any]:
    """The payload's duties minus every deferral in force at read time.

    A snapshot is computed at one instant and can be read many seconds later,
    and ``crew ack`` records its deferral on the run's live pointer without
    republishing the session's snapshot, so the list a fresh snapshot carries
    may still name a duty the coordinator has already excused. The deferrals
    are therefore re-applied here, where a stop would refuse, against the
    pointers as they read now. The acknowledgement's own deadline bounds the
    effect: a deferral that has expired is not in force, so the duty returns to
    the list and the stop blocks again.

    The read is paid only when a deferral is recorded: with none in force at
    publish and none since, re-partitioning cannot change the list, and the
    derivation module that reads them carries the rest of the crew facade,
    which the prompt path must never load.
    """
    if not payload.get("acknowledged") and not snapshot_module().deferrals_recorded(
        project
    ):
        return payload
    module = _obligations_module()
    items = list(payload.get("obligations") or ())
    identities = {(item.get("run_id"), item.get("kind")) for item in items}
    items.extend(
        item
        for item in payload.get("acknowledged") or ()
        if (item.get("run_id"), item.get("kind")) not in identities
    )
    in_force = module._acknowledgements_in_force(project, now=datetime.now(tz=UTC))
    owed, deferred = module._partition_acknowledged(items, in_force)
    summary = payload.get("summary")
    summary = dict(summary) if isinstance(summary, Mapping) else {}
    summary["count"] = len(owed)
    summary["oldest_age_seconds"] = max(
        (int(item.get("age_seconds") or 0) for item in owed), default=0
    )
    return {
        **payload,
        "obligations": owed,
        "acknowledged": deferred,
        "summary": summary,
    }


def _blocking_items(items: Sequence[Any]) -> list[Any]:
    """The duties a stop is held open for, in list order.

    Only the rows a coordinator can act on hold the turn open, which is the
    same predicate that decides what the checklist prints in full: a queue, a
    stalled request and a review the reflex still owes inside its window are
    all waits no action at this session shortens, so a stop that refused on
    them would ask for work the coordinator cannot do.
    """
    return [
        item
        for item in items
        if not isinstance(item, Mapping) or _row_is_actionable(item)
    ]


def _stop(payload: dict[str, Any]) -> int:
    """Block once per combined duty change across the session's followed projects.

    Every stale project shares one wall-clock derivation budget. A project
    whose budget expires contributes its not-current reason, while duties
    known in another project still hold the turn open.
    """
    sessions = locate_sessions(payload)
    if not sessions:
        return 0
    deadline = time.monotonic() + stop_derivation_budget()
    answers = [
        (
            project,
            session,
            _project_answer(
                project, session, stop_budget=max(0.0, deadline - time.monotonic())
            ),
        )
        for project, session in sessions
    ]
    project, session = sessions[0]
    resolved = _combined_obligations(answers)
    items = resolved.get("obligations") or ()
    digest_file = digest_path(project, session)
    stop_digest_file = stop_digest_path(project, session)
    if not items:
        _clear_digest(digest_file)
        _clear_digest(stop_digest_file)
        note = _answer_note(answers)
        if note and not payload.get("stop_hook_active"):
            sys.stdout.write(json.dumps({"systemMessage": note}))
        return 0
    blocking = _blocking_items(items)
    if not blocking:
        _clear_digest(stop_digest_file)
        return 0
    blocking_digest = duty_digest(blocking)
    if _read_digest(stop_digest_file) == blocking_digest:
        return 0
    if not payload.get("stop_hook_active"):
        checklist = format_checklist(resolved, note=_answer_note(answers))
        sys.stdout.write(json.dumps({"decision": "block", "reason": checklist}))
    _write_digest(stop_digest_file, blocking_digest)
    return 0


def _read_payload() -> dict[str, Any]:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    return payload if isinstance(payload, dict) else {}


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    mode = ""
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--hook" and index + 1 < len(arguments):
            mode = arguments[index + 1]
            index += 2
            continue
        if argument.startswith("--hook="):
            mode = argument.split("=", 1)[1]
        index += 1

    payload = _read_payload()
    if mode not in {"prompt", "stop"}:
        return 0
    try:
        if mode == "prompt":
            return _prompt(payload)
        return _stop(payload)
    except Exception as exc:  # noqa: BLE001 - a hook never kills the session it guards
        sys.stderr.write(f"coordinator_obligations: {exc}\n")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
