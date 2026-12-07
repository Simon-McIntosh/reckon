# ruff: noqa: I001, UP035
from __future__ import annotations
import contextlib
import ctypes
import dataclasses
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import (
    Path,
)
from typing import (
    Any,
    Callable,
    Iterable,
    Mapping,
)
from reckon import (
    _backends,
    _store,
)
from reckon.crew import host_heartbeat, lane_login_watch, oom_priority
from reckon.crew.dispatch_claims import (
    CLAIM_GRACE_OBSERVATIONS_NAME,
    CLAIM_GRACE_OBSERVATION_LIMIT,
    _leave_dispatch_in_flight,
    read_claim,
)
from reckon._timestamps import (
    parse_utc,
)
from reckon.env_duration import read_duration_override
from reckon.crew.fleet_supervisor import (
    RECORD_NAME,
    REQUEST_FIFO_NAME,
    state_directory,
)
from reckon.crew.node import (
    _TERMINAL_RUN_PHASES,
    CrewError,
)
from reckon.crew.recovery import (
    stream_paths_newest_first,
)
from reckon.crew.routing import (
    _boundary_tree_roots,
    _repository_tree_snapshot,
    signal_worker,
)
from reckon.crew.process_liveness import (
    LIVENESS_PLACED,
    LIVENESS_UNKNOWN,
    LivenessReading,
)
from reckon.crew.process_signal import (
    _run_uses_step,
    argv_uses_step,
    signal_pending_step_client,
)
from reckon.crew.runs import (
    PointerLockHeldError,
    _mutate_pointer,
    _pointer_lock,
    _process_start_time,
    _utc_now,
    _write_json,
    crew_home,
    dispatch_field,
    find_handover,
    placement_job_alive,
    pointer_path,
    pid_belongs_to_the_station,
    process_alive,
    read_pointer,
    record_process_alive,
    run_dir,
    scheduler_job_reason,
    scheduler_job_state,
    scheduler_kill_class,
)


# Every worker this process has launched but not yet waited on. The waiting is
# the reaper's, not the caller's: an ordinary dispatch CLI is gone before its
# worker finishes, and a long-lived follower that sweeps on a cadence only
# looks again at the next tick, so between a worker finishing and someone
# observing it, it would sit unreaped. A defunct child is still a live pid to
# a zero-signal liveness probe, which is exactly how a finished resume reads
# as running and refuses the next one. The follower reaps what it launched, so
# no corpse exists for that probe to misread. Owned by the process that called
# :func:`_spawn`, because only the parent may wait on a child.
_LAUNCHED_WORKERS: set[int] = set()
# What each launched pid was launched as, so a reap can judge the exit against
# the run it belongs to. A pid is only ever in both this map and the set above
# together; the map is popped with the pid.
_LAUNCHED_WORKER_RUNS: dict[int, dict[str, Any]] = {}
# The Popen handle for each launched pid, held until the reap collects it. A
# Popen dropped while its child is still running is reaped by the object's own
# finaliser, so a worker that exits the instant it starts can have its status
# taken before the reaper asks, leaving the reaper an ECHILD and the run with
# no record of why it ended. Holding the handle keeps the status for the wait
# that was always meant to collect it. Popped with the pid, in the same lock
# block as the two maps above.
_LAUNCHED_WORKER_PROCESSES: dict[int, subprocess.Popen] = {}
_LAUNCHED_WORKERS_LOCK = threading.Lock()
_LAUNCHED_WORKERS_WAKE = threading.Event()
# The reaper thread, once started, behind the same lock as the set it guards.
# A mutable holder rather than a rebound global so the start-once guard can
# record it without a module-level reassignment.
_LAUNCHED_WORKER_REAPER: dict[str, threading.Thread | None] = {"thread": None}


# The stream file a launch writes its turn records into. A launch that produced
# no byte of it never reached a model: the process is gone, so there is no turn
# to wait for and no session to reuse, and the run is stopped rather than
# retried. Named as a phase so every reader of the pointer sees the same thing.
LAUNCH_FAILED_PHASE = "launch-failed"

#: The failure kind for a launch the harness killed because the lane's login was
#: rejected. Distinct from ``launch-failed`` because the remedy is the lane's
#: credential, not the node's command, and it is a property of the lane rather
#: than of this run.
LANE_LOGIN_FAILURE_KIND = lane_login_watch.LANE_LOGIN_FAILURE_KIND

# How much of the failed launch's stderr is kept on the run. Enough for a
# traceback or an exec diagnostic, bounded so a chatty backend cannot grow a
# pointer without limit.
_LAUNCH_FAILURE_STDERR_BYTES = 2048


def _launched_worker_record(
    plan: _backends.LaunchPlan, log_path: Path, stderr_path: Path
) -> dict[str, Any] | None:
    """Describe a launched worker, or None when its stream names no run.

    The stream path is ``<run dir>/<turn>.jsonl``, so the run it belongs to is
    the directory's name. A launch outside a run directory — a lane probe —
    hands back None and is reaped exactly as before.
    """
    run_id = Path(log_path).parent.name
    if not run_id or Path(log_path).parent != run_dir(run_id):
        return None
    return {
        "run_id": run_id,
        "stream_path": str(log_path),
        "stderr_path": str(stderr_path),
        "argv": list(plan.argv),
        "backend": plan.backend,
        "dialect": plan.dialect,
    }


def _release_in_flight_dispatch(log_path: Path) -> None:
    """Mark the dispatch whose stream this is as having reached its worker.

    The stream path is ``<run dir>/<turn>.jsonl``, so the run it belongs to is
    the directory's name. A launch outside a run directory — a lane probe —
    names no dispatch and releases nothing. A service re-executing after this
    point no longer has this dispatch to wait for: the worker exists, so
    replacing the image orphans nothing.
    """
    run_id = Path(log_path).parent.name
    if run_id and Path(log_path).parent == run_dir(run_id):
        _leave_dispatch_in_flight(run_id)


def _placement_job_state(
    placement: Mapping[str, Any] | None, job_id: Any
) -> str | None:
    """The scheduler's state for a placed job, or None when it cannot be read."""
    if not placement:
        return None
    try:
        return scheduler_job_state(placement, job_id)
    except (OSError, CrewError):
        return None


def _placement_job_alive(
    placement: Mapping[str, Any] | None, job_id: Any
) -> bool | None:
    """Whether a placed job is still in the system, or None when unread."""
    if not placement:
        return None
    try:
        return placement_job_alive({"placement": placement, "job_id": job_id})
    except (OSError, CrewError):
        return None


def _placed_record_identity(run_id: str) -> tuple[dict[str, Any] | None, Any]:
    """The placement and job id a run's pointer carries, reading it once.

    A reap holds nothing but the launched plan, so the run's own pointer is the
    only place the placement was ever recorded. A pointer that cannot be read —
    reclaimed between the reap and this question — answers no placement, which
    leaves the reap on its original empty-stream rule.
    """
    try:
        pointer = read_pointer(run_id)
    except CrewError:
        return None, None
    placement = pointer.get("placement")
    if not isinstance(placement, Mapping) or not placement:
        return None, None
    return dict(placement), pointer.get("job_id")


def _wait_status_record(exit_status: int) -> dict[str, Any]:
    """How the launcher's wait on its own child ended, as two distinct cases.

    ``os.waitstatus_to_exitcode`` negates the signal number when the process was
    terminated rather than exited, so the sign carries the whole distinction and
    a reader must not have to know that to act on it: the two cases want
    different responses. A signalled process chose nothing, so it records no
    exit code and names the signal that ended it; an exited one records its code
    and names no signal. A signal outside the named set — a realtime signal, for
    instance — is still recorded by number, so an unfamiliar kill is legible
    rather than dropped.
    """
    record: dict[str, Any] = {"exit_code": None, "signal": None, "signal_name": None}
    if exit_status < 0:
        number = -exit_status
        record["signal"] = number
        try:
            record["signal_name"] = signal.Signals(number).name
        except ValueError:
            record["signal_name"] = f"signal {number}"
    else:
        record["exit_code"] = exit_status
    return record


def _launch_failure_record(
    launched: Mapping[str, Any],
    *,
    exit_status: int,
    placement: Mapping[str, Any] | None = None,
    job_id: Any = None,
) -> dict[str, Any]:
    """The one record written for a launch that exited before any turn.

    A placed launch is charged to a scheduler job, so its exit status is the
    scheduler client's rather than the worker's and the payload log, not that
    status, is what decides whether the work ran; the job's own terminal state
    and reason are recorded beside it. A job the scheduler ended at a time or
    memory limit is named distinctly, because resubmitting it unchanged fails
    the same way.
    """
    stderr_tail = ""
    try:
        raw = Path(str(launched["stderr_path"])).read_bytes()
        stderr_tail = raw[-_LAUNCH_FAILURE_STDERR_BYTES:].decode("utf-8", "replace")
    except OSError:
        stderr_tail = ""
    state = _placement_job_state(placement, job_id)
    reason = scheduler_job_reason(placement, job_id)
    refusal = lane_login_watch.login_refusal(stderr_tail)
    kind = (
        scheduler_kill_class(state, reason)
        or (LANE_LOGIN_FAILURE_KIND if refusal else LAUNCH_FAILED_PHASE)
    )
    record = {
        "recorded_at": _utc_now(),
        "kind": kind,
        "backend": str(launched.get("backend") or ""),
        "dialect": str(launched.get("dialect") or ""),
        "exit_status": exit_status,
        "argv": list(launched.get("argv") or ()),
        "stderr_tail": stderr_tail,
        "stream_path": str(launched.get("stream_path") or ""),
        **_wait_status_record(exit_status),
    }
    if refusal:
        record["lane_login_refusal"] = refusal
    if placement:
        record["scheduler_state"] = state
        record["scheduler_reason"] = reason
    return record


def _empty_stream_launch_failure(
    record: Mapping[str, Any], data: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The launch-failure entry for a run that died before writing a turn.

    A stream of zero bytes means the worker exited before its first event, so
    nothing in the stream explains the exit and the reason sits in the run's
    stderr, where no reader looked. The entry is built only when stderr carries
    something to quote: a process that exited with nothing in either file is an
    orphan with no reason to attach, and claiming a launch failure there would
    name an end that was never recorded. The shape is the one the launcher's
    reap writes, so a reader of ``launch_failures`` sees one vocabulary however
    the failure was found.
    """
    stream = Path(str(record.get("log_path") or ""))
    if _stream_began(stream):
        return None
    try:
        raw = Path(str(record.get("stderr_path") or "")).read_bytes()
    except OSError:
        return None
    tail = raw[-_LAUNCH_FAILURE_STDERR_BYTES:].decode("utf-8", "replace").strip()
    if not tail:
        return None
    refusal = lane_login_watch.login_refusal(tail)
    entry: dict[str, Any] = {
        "recorded_at": _utc_now(),
        "kind": LANE_LOGIN_FAILURE_KIND if refusal else LAUNCH_FAILED_PHASE,
        "backend": str(record.get("backend") or ""),
        "dialect": str(record.get("dialect") or ""),
        "argv": list(dispatch_field(record, "argv") or ()),
        "stderr_tail": tail,
        "stream_path": str(stream),
    }
    if refusal:
        entry["lane_login_refusal"] = refusal
    exit_status = data.get("exit_status")
    if isinstance(exit_status, int) and not isinstance(exit_status, bool):
        entry["exit_status"] = exit_status
        entry.update(_wait_status_record(exit_status))
    return entry


def _record_launch_failure(launched: Mapping[str, Any], *, exit_status: int) -> None:
    """Record how a launched worker's process ended, on its run.

    Every reap records the exit the launcher observed, except where the payload log
    tells us the status is not the worker's to report. A run whose stream is
    non-empty otherwise reads as still working with no trace of its process
    having gone, which is how a worker ended by a signal stays
    indistinguishable from a live one. The payload log, not the step's exit
    status, still decides whether a worker turn ran: a placed launch's exit
    status belongs to the scheduler client, and a step the scheduler reports
    COMPLETED can still have aborted before reaching a model. A non-empty
    stream is a turn that ran whatever the status says, so an unplaced run
    keeps its phase and gains the wait status.

    A launch that wrote no byte at all reached no model: there is nothing to
    resume from and nothing the lift loop can usefully retry. That one is a
    launch failure as well — it records the failure and sets the phase, which
    stops a further lift until a person resumes or completes the run, the
    measured loop of one 0-byte stream every two minutes.
    """
    stream = Path(str(launched.get("stream_path") or ""))
    began = _stream_began(stream)
    run_id = str(launched.get("run_id") or "")
    if not run_id:
        return
    placement, job_id = _placed_record_identity(run_id)
    # The pid that finished is the scheduler client, not the worker, so a job
    # still in the system means the worker has not ended and there is no failure
    # to record yet. Only a job that has left the queue is judged.
    if placement and _placement_job_alive(placement, job_id) is True:
        return
    if began and placement:
        # A placed launch's wait status is the scheduler client's, not the
        # worker's, so a run whose payload log shows a turn ran has nothing
        # here that describes the worker: the client's status says nothing
        # about a process the scheduler still owns. A placed run that wrote no
        # byte is judged on the payload log, exactly as before.
        return
    wait_status = _wait_status_record(exit_status)
    failure = (
        None
        if began
        else _launch_failure_record(
            launched,
            exit_status=exit_status,
            placement=placement,
            job_id=job_id,
        )
    )
    backend = str(launched.get("backend") or "")
    if failure is not None and failure.get("kind") == LANE_LOGIN_FAILURE_KIND:
        # One refusal is enough to say the lane cannot serve: record it where
        # dispatch, admission and the picker all read it, keyed by the lane and
        # carrying the run it killed.
        lane_login_watch.mark_login_dead(
            backend,
            refusal=str(failure.get("lane_login_refusal") or ""),
            run_id=run_id,
            dialect=str(launched.get("dialect") or ""),
        )
    elif began:
        # A launch on the lane wrote its first turn, so whatever refused the
        # login before now works.
        lane_login_watch.record_launch_reached_a_turn(backend)

    def mutation(pointer: dict[str, Any]) -> dict[str, Any]:
        phase = str(pointer.get("phase") or "")
        if phase == LAUNCH_FAILED_PHASE or phase in _TERMINAL_RUN_PHASES:
            return pointer
        pointer["wait_status"] = wait_status
        if failure is None:
            return pointer
        pointer["phase"] = LAUNCH_FAILED_PHASE
        failures = list(pointer.get("launch_failures") or ())
        failures.append(failure)
        pointer["launch_failures"] = failures
        return pointer

    try:
        _mutate_pointer(run_id, mutation)
    except CrewError:
        # The pointer was reclaimed between the reap and the write; there is
        # no run left to mark, which is not this reaper's failure to report.
        return


def _reap_launched_workers() -> None:
    """Wait on every finished worker this process launched, without blocking.

    Only the pids written here are touched. A child a caller manages
    synchronously — a condition probe, a lane probe — is never a member, so
    this cannot reap it out from under its own ``wait``. A pid that no longer
    names a child has already been reaped or never was one; it is dropped so
    the loop does not probe a reused identifier forever.
    """
    with _LAUNCHED_WORKERS_LOCK:
        pending = list(_LAUNCHED_WORKERS)
    for pid in pending:
        try:
            got, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            with _LAUNCHED_WORKERS_LOCK:
                _LAUNCHED_WORKERS.discard(pid)
                _LAUNCHED_WORKER_PROCESSES.pop(pid, None)
                _LAUNCHED_WORKER_RUNS.pop(pid, None)
            continue
        except OSError:
            continue
        if got:
            with _LAUNCHED_WORKERS_LOCK:
                _LAUNCHED_WORKERS.discard(pid)
                _LAUNCHED_WORKER_PROCESSES.pop(pid, None)
                launched = _LAUNCHED_WORKER_RUNS.pop(pid, None)
            if launched is not None:
                _record_launch_failure(
                    launched, exit_status=os.waitstatus_to_exitcode(status)
                )


def _worker_reaper_loop() -> None:
    """Poll the launched-worker set until the process dies.

    A daemon thread so it lives exactly as long as the process that owns the
    sweep — a short-lived dispatch CLI exits and takes it with it, a long-lived
    follower keeps it for the life of the session. It wakes promptly while work
    is outstanding and slows to a heartbeat when there is nothing to wait on.
    """
    while True:
        _LAUNCHED_WORKERS_WAKE.clear()
        with _LAUNCHED_WORKERS_LOCK:
            outstanding = bool(_LAUNCHED_WORKERS)
        _reap_launched_workers()
        # A registration then wakes this loop immediately, so a worker that
        # finishes seconds after launch is reaped seconds after registration
        # rather than on the next idle heartbeat. The slow branch only runs
        # when nothing is outstanding, and only decides how long to nap.
        _LAUNCHED_WORKERS_WAKE.wait(0.1 if outstanding else 2.0)


def _ensure_launched_worker_reaper() -> None:
    """Start the process's reaper whenever no live reaper is running.

    The recorded thread object is not evidence that the thread is running: a
    thread that ended for any reason — an uncaught exception in the poll loop
    — leaves its object in the holder, and a start-once guard keyed to the
    object would then silently stop reaping for the life of the process.
    """
    with _LAUNCHED_WORKERS_LOCK:
        recorded = _LAUNCHED_WORKER_REAPER["thread"]
        if recorded is not None and recorded.is_alive():
            return
        thread = threading.Thread(
            target=_worker_reaper_loop,
            name="reckon-worker-reaper",
            daemon=True,
        )
        thread.start()
        _LAUNCHED_WORKER_REAPER["thread"] = thread


# The launched-worker set crosses a follower's in-place process reload in the
# environment, which a process image replacement preserves. A file would
# survive too, but a stale file from a replacement that never happened could
# be adopted by an unrelated later process; the env var dies with the process
# and only this handover consumes it. A pipe survives as well and offers
# nothing over an env var, and module state is the carrier the replacement
# destroys, which is the defect the handover exists to fix.
_LAUNCHED_WORKERS_HANDOVER_ENV = "RECKON_FOLLOWER_LAUNCHED_PIDS"


def _export_launched_workers_for_reexec() -> None:
    """Hand the outstanding launched pids to the follower's replacement image.

    A follower that adopts newly installed code replaces its own process image
    with ``os.execv``. The replacement keeps the pid and every parent-child
    relationship and destroys all threads and module state, so a reaper thread
    and the launched-worker set built before the swap vanish even though the
    process is still the parent of the children it launched. Those children
    can then never be collected by anyone: their parent is alive, so they are
    not reparented to the init process that would collect them, and the new
    image has forgotten them. The reloader already carries its reader
    checkpoint across the boundary in the environment, so the pids cross the
    same way, at the same moment. Only outstanding pids are exported: a
    follower that launched nothing hands over nothing and the new image starts
    clean.
    """
    with _LAUNCHED_WORKERS_LOCK:
        outstanding = sorted(_LAUNCHED_WORKERS)
        carried = {
            str(pid): dict(_LAUNCHED_WORKER_RUNS[pid])
            for pid in outstanding
            if pid in _LAUNCHED_WORKER_RUNS
        }
    if outstanding:
        os.environ[_LAUNCHED_WORKERS_HANDOVER_ENV] = json.dumps(
            {"pids": outstanding, "runs": carried}
        )
    else:
        os.environ.pop(_LAUNCHED_WORKERS_HANDOVER_ENV, None)


def _inherited_child_pids() -> list[int]:
    """The pids the kernel lists as this process's own children.

    A child the previous image started and never registered is still this
    process's child after an image replacement, and nothing in the new image
    refers to it, so nothing would ever wait on it. An empty answer is the
    honest one both for a process that has just started, which owns no
    children, and for a kernel that does not publish the list: a missing list
    is no reason to refuse to start.
    """
    from reckon.crew.recovery_liveness import _process_children

    return [pid for pid in (_process_children(os.getpid()) or ()) if pid > 0]


def _adopt_launched_workers_from_reexec() -> None:
    """Register pids handed across a process image replacement, or start clean.

    The new follower image after an ``os.execv`` owns the kernel's child set:
    the pids its previous image launched are still its children, and so is
    every other child that image left. Registering them makes the reaper their
    owner again, because it is the same process and remains their parent. A
    carrier that is absent, empty or unparseable registers no carried pid and
    does not raise, because a follower that refuses to start is worse than one
    that misses a reap.

    The child scan covers what the carrier cannot: a child the previous image
    held no record of. Those pids are registered with no run record, so the
    reaper collects their exit silently, having no launch of its own to judge.
    A process that has just started owns no children, and a child the new
    image starts later is never scanned, so its own ``Popen`` keeps its exit
    status.
    """
    inherited = _inherited_child_pids()
    with _LAUNCHED_WORKERS_LOCK:
        _LAUNCHED_WORKERS.update(inherited)
        adopted = bool(inherited)
        if adopted:
            _LAUNCHED_WORKERS_WAKE.set()

    raw = os.environ.pop(_LAUNCHED_WORKERS_HANDOVER_ENV, "")
    payload: Any = None
    if raw:
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            payload = None
    # A bare pid list is the older carrier; the mapping is the current one.
    # Any other parsed type — a scalar, a string — is unparseable as a carrier
    # and starts the new image clean rather than raising from the iteration.
    pids: list[int] = []
    runs_carried: Any = {}
    if isinstance(payload, dict):
        pids = [int(pid) for pid in payload.get("pids") or ()]
        runs_carried = payload.get("runs") or {}
    elif isinstance(payload, (list, tuple)):
        pids = [int(pid) for pid in payload]
    with _LAUNCHED_WORKERS_LOCK:
        _LAUNCHED_WORKERS.update(pids)
        for pid in pids:
            entry = runs_carried.get(str(pid))
            if isinstance(entry, dict):
                _LAUNCHED_WORKER_RUNS[pid] = dict(entry)
        adopted = adopted or bool(pids)
        if adopted:
            _LAUNCHED_WORKERS_WAKE.set()
    if adopted:
        _ensure_launched_worker_reaper()


def _launched_prior_session(plan: _backends.LaunchPlan | None) -> str | None:
    """Return the prior session this launch carried into argv, or None.

    A backend's ``session_reuse`` setting says the lane permits a run to
    continue an earlier session; only the command line says whether this run
    did. The plan records the session it was handed, and the answer is read
    back off the launch plan argv so a plan naming a session in its command line
    does not carry is not reported as a resumption.
    """
    if plan is None:
        return None
    session = plan.resumed_session
    if not session:
        return None
    carried = str(session)
    if str(session) not in [str(token) for token in plan.argv]:
        return None
    return carried


class LaunchResolutionError(CrewError):
    """A backend command could not be resolved against the launching PATH."""


def _current_host_facts() -> Any:
    """Read placement once at the decision that consumes it."""
    from reckon import host

    return host.host_facts()


def _record_launcher_job(run_id: str, record: Mapping[str, Any]) -> str | None:
    """Record on the run's pointer the allocation a CLI launch runs inside.

    A foreign run is proved gone by the job it ran inside leaving the queue, so
    a launch made inside an allocation has to say which job that is: the pid a
    foreign pointer records names nothing the reading host can probe. Only a
    CLI launch is given the field. An in-harness run executes inside whatever
    holds its orchestrator, so that allocation is not the run's own, and a
    placed run already answers through the ``job_id`` its placement writes;
    recording a launcher job beside either would name a job the run does not
    run in.

    ``record`` is the pointer the caller already read, so a launch outside an
    allocation or on a shape that takes no field costs no write at all. The
    conditions are read again under the pointer's lock, where the write itself
    decides. Answers the job id the pointer now carries, or None.

    The id comes from ``host_facts``, which owns the reading of
    ``FLEET_JOB_ID``, ``SLURM_JOB_ID`` and the ``SLURM_JOBID`` alias and picks
    the one this process's own cgroup names, so a launch made inside a step of
    the fleet job does not record the fleet's allocation instead of its own.

    A pointer that cannot be rewritten leaves the launch to proceed as it did
    before the field existed, which is a reading this change keeps unknown
    rather than a launch it refuses.
    """
    if str(record.get("launch") or "") != "cli" or record.get("job_id"):
        return None
    if str(record.get("launcher_host") or "") != _reservation_host():
        # The pointer names another machine: the attempt this launch prepares is
        # not the one that ran inside this allocation, and stamping this job on
        # it would name an allocation the run never ran in. A reading that names
        # a job the node's answer does not carry stays unknown, so the cost of
        # declining here is a run that keeps the unknown it had.
        return None
    # The host's own placement reading answers which job this process runs
    # inside, so the environment names are read in one place rather than
    # again here. Reading it last keeps a launch that takes no field free of
    # the probe.
    job_id = _current_host_facts().job_id
    if not job_id:
        return None
    if record.get("launcher_job_id") == job_id:
        return job_id

    def mutation(pointer: dict[str, Any]) -> dict[str, Any]:
        if str(pointer.get("launch") or "") != "cli" or pointer.get("job_id"):
            return pointer
        if str(pointer.get("launcher_host") or "") != _reservation_host():
            return pointer
        pointer["launcher_job_id"] = job_id
        return pointer

    try:
        written = _mutate_pointer(run_id, mutation)
    except (CrewError, OSError):
        return None
    return job_id if written.get("launcher_job_id") == job_id else None


def _worker_shim_directory() -> Path:
    """Return the scheduler-shim directory from its owning module."""
    from reckon.nested_launch import shim_directory

    return shim_directory()


def _worker_git_shim_directory() -> Path:
    """Return the git-shim directory from its owning module."""
    from reckon.worker_git_shim import worker_shim_directory

    return worker_shim_directory()


def _worker_host_line(facts: Any, run_directory: str | Path) -> str:
    """State the compute-host contract in one worker-prompt line.

    The forbidden form and both routes out are composed from the nested-launch
    declaration rather than restated here, so the line, the shim's refusal and
    the role digests never disagree about which verb leaves the held job.
    """
    if not facts.in_allocation:
        return ""
    from reckon import nested_launch as nested

    node = facts.node or "unknown"
    job = facts.job_id or "unknown"
    scratch = "/tmp"  # noqa: S108 — the host probe's explicit scratch path
    tmp_clause = (
        f"{scratch} is node-local"
        if facts.tmp_is_node_local
        else f"{scratch} is not node-local"
    )
    examples = " or ".join(nested.PARTITION_EXAMPLES)
    return (
        f"HOST — ALLOCATION: node {node}; job {job}; {tmp_clause}; the work "
        "runs in place — do not open an srun or salloc step in this job. "
        f"Heavy work that does not belong here goes to {nested.PARTITION_ROUTE} "
        f"(for example on {examples}) when the done-when names one. "
        f"{nested.NESTED_SRUN_SENTENCE} A deliberate nested launch is enabled "
        f"by setting {nested.OVERRIDE_ENV}=1. Logs a later reader needs go "
        f"under {run_directory}."
    )


def declared_backend_search_path(backend: Mapping[str, Any] | None) -> list[str]:
    """Directories a resolved backend declares for finding its command.

    A backend's location is a fact about the host, not about the shell that
    happens to launch it, so the declaration is read from the backend entry the
    caller already holds rather than from the launcher's environment. Reading it
    from that entry is what lets a project layer's ``search_path`` apply: a
    reader that resolved the flight config without the project would see the
    host layer's entry and miss a directory the project supplied.

    The expansion is owned by :func:`reckon._backends.backend_search_directories`
    so a launch plan resolves it by exactly the rule a reader here does.
    """
    return list(_backends.backend_search_directories(backend))


def _declared_search_path_for_backend_name(backend_name: str | None) -> list[str]:
    """Read one backend's declared search path by name from the flight layer.

    A launch path that holds no resolved backend entry — a plan built earlier
    and carried by name — reads the host layer's declaration here. Callers
    holding a project-resolved entry pass it to
    :func:`declared_backend_search_path` instead, so a project layer's
    declaration is never missed.
    """
    if not backend_name:
        return []
    from reckon import flight

    backends = flight.resolve().config.get("backends") or {}
    return declared_backend_search_path(backends.get(str(backend_name)) or {})


def launch_search_path(
    environment: Mapping[str, str] | None = None,
    *,
    facts: Any | None = None,
    fenced: bool = False,
    backend: Mapping[str, Any] | None = None,
    backend_name: str | None = None,
    search_directories: Iterable[str] | None = None,
) -> str:
    """Return the effective worker PATH for one launch.

    The git shim is first on an unfenced worker's path, inside an allocation or
    out of one: it refuses a mutating verb aimed at a repository other than the
    run's worktree, which is a hazard wherever the worker runs. A fenced worker
    does not carry it. The fence already seals every checkout under the code
    root and every other worktree in the pool read-only, and re-opens only the
    run's own worktree, its git directory and the shared object store, so the
    kernel refuses the same writes the shim would. The shim starts an
    interpreter on every git call, about 1,900 file operations on shared
    storage, and a fenced fleet spent that on a guarantee it already had. The
    scheduler shims accompany every fenced worker so its submitted tasks
    re-enter the fence. They also accompany unfenced workers inside an
    allocation to refuse implicit nested launches.

    An inherited entry holding a reckon shim for any of those tools is dropped,
    whichever checkout it belongs to. A dispatch from a worktree or a copy of
    reckon inherits the main checkout's shims from the worker it runs in, and
    two checkouts' shims on one path resolve to each other rather than to the
    real tool.

    The directories the resolved ``backend`` declares follow every inherited
    entry, so a launcher whose environment omits an installed backend's
    directory still searches the one the flight layer declares, and an
    inherited directory that already carries the command wins. A caller holding
    only a backend name passes ``backend_name`` and the host layer is read.

    ``search_directories`` is the list a launch plan already resolved for its
    backend, and it wins over both of those reads: a reader holding the plan
    takes the directories from it rather than resolving the flight layers a
    second time, so a resumed attempt composes the PATH the first launch did.
    """
    from reckon.shim_lookup import holds_shim

    merged = {**os.environ, **(environment or {})}
    inherited = str(merged.get("PATH") or os.defpath)
    placement = _current_host_facts() if facts is None else facts
    git_shims = str(_worker_git_shim_directory())
    directories = [] if fenced else [git_shims]
    if fenced or placement.in_allocation:
        directories.append(str(_worker_shim_directory()))
    # An inherited git shim is dropped even when this launch prepends none, so
    # a fenced worker's git resolves to the real tool rather than to a shim
    # some other checkout left on the path it inherited.
    stripped = [git_shims, *directories]
    resolved = {os.path.realpath(directory) for directory in stripped}
    shimmed = sorted(
        {name for directory in stripped for name in _shim_names(directory)}
    )
    inherited_entries = [
        entry
        for entry in inherited.split(os.pathsep)
        if entry
        and os.path.realpath(entry) not in resolved
        and not holds_shim(entry, shimmed)
    ]
    # The declared directories go last, so an inherited PATH that already
    # carries a directory always wins over the flight layer's declaration.
    inherited_resolved = {os.path.realpath(entry) for entry in inherited_entries}
    declared = (
        [os.path.expanduser(str(entry)) for entry in search_directories]
        if search_directories is not None
        else declared_backend_search_path(backend)
        if backend is not None
        else _declared_search_path_for_backend_name(backend_name)
    )
    declared_entries = [
        entry
        for entry in declared
        if os.path.realpath(entry) not in resolved
        and os.path.realpath(entry) not in inherited_resolved
    ]
    return os.pathsep.join([*directories, *inherited_entries, *declared_entries])


def _shim_names(directory: str) -> list[str]:
    """The tool names the shim directory stands in for."""
    try:
        return [entry.name for entry in os.scandir(directory) if entry.is_file()]
    except OSError:
        return []


def _persisted_worker_environment(
    environment: Mapping[str, str] | None = None,
    *,
    facts: Any | None = None,
    fenced: bool = False,
    backend_name: str | None = None,
    search_directories: Iterable[str] | None = None,
) -> dict[str, str]:
    """Return only the launch overlay safe to persist in a run record."""
    persisted = dict(environment or {})
    for key in (
        "RECKON_RUN_ID",
        "RECKON_SESSION_ID",
        "RECKON_MANIFEST",
        "RECKON_ATTEMPT_STARTED_AT",
    ):
        persisted.pop(key, None)
    headers = str(persisted.get("ANTHROPIC_CUSTOM_HEADERS") or "").splitlines()
    if (
        len(headers) >= 2
        and headers[-2].startswith("X-Reckon-Run-Id:")
        and headers[-1].startswith("X-Reckon-Session:")
    ):
        headers = headers[:-2]
        if headers:
            persisted["ANTHROPIC_CUSTOM_HEADERS"] = "\n".join(headers)
        else:
            persisted.pop("ANTHROPIC_CUSTOM_HEADERS", None)
    placement = _current_host_facts() if facts is None else facts
    persisted["PATH"] = launch_search_path(
        environment,
        facts=placement,
        fenced=fenced,
        backend_name=backend_name,
        search_directories=search_directories,
    )
    # The worker shims on that PATH start an interpreter that can import the
    # package. A launch composed out of a composing process that runs out of a
    # reload image or any tree without a ``.venv`` has none to fall back on, so
    # the composing process names its own interpreter here, beside the PATH, and
    # every shim the worker runs resolves it first however this process was
    # started or reloaded. A caller that already named one keeps it. The name
    # has a single owner, the reloader that hands it to a replacement image, so
    # the two writers cannot drift apart; imported here because the reloader's
    # module imports this one.
    from reckon.crew_follow_commands import _SHIM_PYTHON_ENV

    if not persisted.get(_SHIM_PYTHON_ENV):
        persisted[_SHIM_PYTHON_ENV] = sys.executable
    return persisted


# A worker's scratch lives and dies with its run. The host's temp root is
# node-local and shared by every session on the machine, so a run that writes
# there unattended leaves entries nothing owns and nothing removes. Each run is
# therefore handed a private directory beneath a reckon-owned root, named for
# its run id, and pointed at it by TMPDIR; promotion and discard remove that
# directory. Release also removes direct siblings bearing that run's timestamp
# stem, because worker-created basetemps may sit beside TMPDIR. Other run ids
# remain outside the release's reach.
WORKER_SCRATCH_ROOT_ENV = "RECKON_WORKER_SCRATCH_ROOT"
WORKER_SCRATCH_ROOT_NAME = "reckon-crew-scratch"
# The node's own tmp, pinned rather than taken from TMPDIR, the way the fleet
# supervisor pins the runtime sockets it owns: the allocator may point TMPDIR at
# shared storage, and a scratch root that followed TMPDIR would then place every
# run's scratch on GPFS and — worse — resolve differently in the dispatcher and
# in the promotion or discard that later removes it, so the removal would miss
# and the directory would leak.
WORKER_SCRATCH_ROOT_DEFAULT = "/tmp"  # noqa: S108 - the node's own tmp, never shared
# The size above which a run's scratch is reported at the moment it lands, so a
# run that wrote gigabytes is visible on its own ledger row rather than only to
# whoever later finds the temp directory full. Node-local disk is a scarce shared
# allocation, so the figure is a report and never a refusal: a run that legitimately
# needs more space is not stopped, it is named.
WORKER_SCRATCH_BUDGET_BYTES = 2 * 1024**3


#: The directory-name prefix a lander gives the base and reference trees it
#: builds under the scratch root. Such a tree is held by the measuring process
#: while it works and is reclaimable once no process holds it.
LANDER_TREE_PREFIX = "landing-base"


class TmpHeadroomError(CrewError):
    """The scratch filesystem cannot admit another worker.

    The refusal carries the free bytes, the floor and a per-owner breakdown of
    what sits under the scratch root, so a coordinator reading it can see whose
    bytes it could reclaim instead of taking a hand census of the machine.
    """

    def __init__(
        self,
        free_bytes: int,
        floor_bytes: int,
        owners: Iterable[Mapping[str, Any]] = (),
    ):
        self.free_bytes = free_bytes
        self.floor_bytes = floor_bytes
        self.owners = [dict(owner) for owner in owners]
        super().__init__(
            f"tmp-headroom-refusal: {free_bytes} bytes free, floor "
            f"{floor_bytes} bytes; {sum(int(owner.get('bytes') or 0) for owner in self.owners)} "
            "reclaimable bytes are named by owner in this refusal; run "
            "`reckon crew gc --project <project>` to reclaim worker scratch"
        )

    def as_refusal(self) -> dict[str, Any]:
        """The refusal fields a JSON answer carries, without the exit code."""
        return {
            "error": "tmp-headroom-refusal",
            "detail": str(self),
            "free_bytes": self.free_bytes,
            "floor_bytes": self.floor_bytes,
            "reclaimable_by_owner": [dict(owner) for owner in self.owners],
        }


def reclaimable_scratch_by_owner(
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Group the bytes under the scratch root by the owner that can reclaim them.

    Three kinds are reported, each with the bytes it holds:

    * ``lander-tree`` — a ``landing-base-*`` tree with no process holding it,
      which is reclaimable now;
    * ``run`` — a run's own scratch directory, named for its run id, carrying
      the id and the session that owns it;
    * ``path`` — anything else, grouped by its top-level path.

    A lander tree a live process still holds is reported with ``held`` true so
    a reader sees it and knows it is not reclaimable rather than finding it
    silently absent. Read-only and best-effort: an unreadable root answers an
    empty list, because this is a report and must never turn a refusal into a
    traceback.
    """
    root = worker_scratch_root() if root is None else Path(root)
    try:
        children = sorted(
            child
            for child in root.iterdir()
            if child.is_dir() and not child.is_symlink()
        )
    except OSError:
        return []
    from reckon.crew.gc import _processes_holding

    owners: list[dict[str, Any]] = []
    live_sessions: dict[str, str] = {}
    try:
        from reckon.crew.runs import list_live

        live_sessions = {
            str(record.get("run_id")): str(record.get("session") or "")
            for record in list_live()
        }
    except Exception:  # noqa: BLE001 - a listing failure must not cost the refusal
        live_sessions = {}
    for child in children:
        size = tree_size_bytes(child)
        name = child.name
        if name.startswith(LANDER_TREE_PREFIX):
            holders = _processes_holding(child)
            held = bool(holders)
            owners.append(
                {
                    "kind": "lander-tree",
                    "path": str(child),
                    "bytes": size,
                    "held": held,
                    "holder_pids": [h.get("pid") for h in (holders or [])],
                }
            )
        elif name in live_sessions or name.startswith("r-"):
            owners.append(
                {
                    "kind": "run",
                    "run_id": name,
                    "session": live_sessions.get(name, ""),
                    "path": str(child),
                    "bytes": size,
                    "held": name in live_sessions,
                }
            )
        else:
            owners.append({"kind": "path", "path": str(child), "bytes": size})
    return owners


def worker_scratch_headroom(
    config: Mapping[str, Any] | None = None,
    *,
    root: Path | None = None,
    statvfs: Callable[[Path], Any] | None = None,
) -> dict[str, int]:
    """The scratch filesystem's free bytes and the floor a dispatch refuses on.

    One measure serves two callers: the refusal this module raises and the
    fleet-wide announcement the station draws *before* free space reaches the
    floor. Both must read the same figure, so the floor is computed here once
    rather than restated by whoever watches the disk.
    """
    probe = worker_scratch_root() if root is None else Path(root)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    stat = (statvfs or os.statvfs)(probe)
    free = stat.f_bavail * stat.f_frsize
    total = stat.f_blocks * stat.f_frsize
    worktree = (config or {}).get("worktree") or {}
    floor = max(
        int(worktree.get("scratch_min_free_bytes", 5 * 1024**3)),
        total * int(worktree.get("scratch_min_free_pct", 10)) // 100,
    )
    return {"free_bytes": free, "floor_bytes": floor}


def require_worker_scratch_headroom(config: Mapping[str, Any]) -> dict[str, int]:
    """Check the filesystem that will hold run scratch before worktree creation."""
    root = worker_scratch_root()
    reading = worker_scratch_headroom(config, root=root)
    if reading["free_bytes"] < reading["floor_bytes"]:
        raise TmpHeadroomError(
            reading["free_bytes"],
            reading["floor_bytes"],
            reclaimable_scratch_by_owner(root),
        )
    return reading


def worker_scratch_root() -> Path:
    """The node-local root every run's scratch directory sits beneath.

    ``RECKON_WORKER_SCRATCH_ROOT`` overrides it, so a test can synthesise a root
    without writing to the host's real temp directory and a caller can place the
    whole fleet's scratch somewhere it would rather own. Without an override the
    root is pinned to the node's own tmp rather than read from ``TMPDIR``: a
    shared-storage ``TMPDIR`` would otherwise move every run's scratch onto GPFS,
    and a ``TMPDIR`` that differs between the dispatcher and the promotion or
    discard that removes the directory would make each resolve a different root,
    so the removal would report the directory absent and leak it.
    """
    override = os.environ.get(WORKER_SCRATCH_ROOT_ENV)
    if override:
        return Path(override)
    return worker_scratch_root_default()


def worker_scratch_root_default() -> Path:
    """The host-wide scratch root, whatever the environment overrides.

    A pass that settles a node's copies on behalf of every run names this root
    rather than reading the override, which a job may have pointed at a private
    directory of its own.
    """
    return Path(WORKER_SCRATCH_ROOT_DEFAULT) / WORKER_SCRATCH_ROOT_NAME


def worker_scratch_dir(run_id: str) -> Path:
    """The scratch directory one run owns, named for its run id."""
    return worker_scratch_root() / str(run_id)


def tree_size_bytes(path: Path, *, limit: int | None = None) -> int:
    """Total bytes of the regular files beneath ``path``, symlinks excluded.

    Taken while the directory still exists, because the size is recorded on the
    run's terminal row at the moment the directory dies and there is no second
    chance to measure it afterwards. A file that cannot be stat'd is skipped
    rather than failing the walk: a size a few bytes short still names the tree
    that filled the disk, while raising here would leave the directory in place.
    ``limit`` bounds the walk, so a caller measuring a directory it does not own
    on a shared temp root cannot be made to traverse a whole corpus; the sum is
    then a floor rather than an exact figure, which is all a report needs.
    """
    total = 0
    seen = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            seen += 1
            if limit is not None and seen > limit:
                return total
            candidate = Path(root) / name
            try:
                if not candidate.is_symlink():
                    total += candidate.stat().st_size
            except OSError:
                continue
    return total


def ensure_worker_scratch(run_id: str) -> Path:
    """Create the run's scratch directory if it is absent and return it.

    Before the directory is made, this host settles the copies of finished runs
    it is holding. A launch, a resume and a lane change all reach here, so a
    host that only ever composes work still clears what earlier runs left on it
    at the one moment it is about to add to the same tree. The pass is
    best-effort: a settling failure must never cost a worker its scratch.
    """
    from reckon.crew.gc import settle_run_scratch

    # A settling failure must never cost a worker its scratch.
    with contextlib.suppress(Exception):
        settle_run_scratch(apply=True)
    path = worker_scratch_dir(run_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _removable_scratch_target(
    run_id: str, recorded_path: str | os.PathLike[str] | None
) -> tuple[Path | None, str]:
    """The directory a run may remove, or ``None`` and the reason it may not.

    Every check the removal depends on lives here so it applies whatever path a
    caller offers. A ``recorded_path`` gets no more reach than the path computed
    from the run id: it must resolve to a direct child of the resolved scratch
    root, its final component must equal the validated run id, and it must be a
    real directory rather than a symlink. A recorded path is therefore only ever
    allowed to equal ``<scratch root>/<run id>`` beneath the root that resolves
    now, so it narrows what may be removed rather than widening it. A record made
    under a scratch root that has since moved names a directory no longer a child
    of the resolved root; it is withheld and left in place, never removed.
    """
    name = str(run_id or "").strip()
    # A run id is a single path component and is never a parent reference. A
    # separator, an absolute path, or a bare "." / ".." names no scratch
    # directory this function may remove: ".." would otherwise resolve to the
    # temp directory itself and be removed.
    if not name or name in {".", ".."} or Path(name).name != name:
        return None, "run id names no scratch directory"
    root = worker_scratch_root()
    path = Path(recorded_path) if recorded_path else root / name
    # Checked before the resolve below, because a symlink resolves to its
    # target and would let a recorded path point anywhere under the root.
    if path.is_symlink():
        return None, "scratch path is a symlink"
    resolved_root = root.resolve()
    try:
        resolved_path = path.resolve()
    except OSError:
        resolved_path = path
    if resolved_path.parent != resolved_root or resolved_path.name != name:
        return None, "scratch path is not the directory this run owns"
    if not path.is_dir():
        return None, "scratch directory is no longer present"
    return path, ""


def remove_worker_scratch(
    run_id: str,
    *,
    recorded_path: str | os.PathLike[str] | None = None,
    budget_bytes: int | None = None,
) -> dict[str, Any]:
    """Remove a run's scratch directories, returning each path and size.

    The path removed is ``<scratch root>/<run id>``, or the ``recorded_path`` a
    dispatch recorded when it created the directory — which is accepted only
    when it names exactly that directory beneath the root that resolves now (see
    ``_removable_scratch_target``), so a record whose scratch field names a
    different run's directory removes nothing. A record made under a scratch
    root that has since moved is therefore withheld and left in place, never
    removed. An absent directory is reported rather than raised: a run whose
    scratch was already reclaimed has nothing left to remove.

    Direct siblings whose names begin with the run's timestamp stem are also
    removed. The size of each removed directory is retained in
    ``scratch_removed_paths``, while ``scratch_bytes`` reports their sum. A
    total above ``budget_bytes`` adds a warning but never refuses removal.
    """
    name = str(run_id or "").strip()
    attempted = (
        Path(recorded_path)
        if recorded_path
        else (worker_scratch_root() / name if name else None)
    )
    path, reason = _removable_scratch_target(run_id, recorded_path)
    result: dict[str, Any] = {
        "scratch_removed": False,
        "scratch_path": str(path or attempted) if (path or attempted) else None,
        "scratch_withheld": reason,
        "scratch_bytes": None,
        "scratch_removed_paths": [],
        # Which host removed what. Node-local scratch is not shared, so a
        # receipt that does not name its host cannot be told apart from one
        # describing a copy elsewhere, and a reader cannot tell which of a
        # run's hosts still holds one.
        "scratch_host": socket.gethostname(),
    }
    if path is None and reason != "scratch directory is no longer present":
        return result
    targets = [path] if path is not None else []
    # A worker may create siblings named for the timestamp stem instead of
    # placing every temporary file below TMPDIR. That stem is unique to the
    # run; only direct, real directories with the same stem are in its reach.
    stem = re.match(r"^(r-\d{8}T\d{12})(?:-|$)", name)
    root = worker_scratch_root()
    if stem and root.is_dir():
        targets.extend(
            child
            for child in root.iterdir()
            if child != path
            and child.name.startswith(stem.group(1))
            and child.is_dir()
            and not child.is_symlink()
        )
    if not targets:
        # No copy on this host is not a failed removal: a release on a host that
        # never ran the worker has nothing to take. It is reported as absent so
        # a reader can tell "removed here" from "there is nothing here".
        result["scratch_absent"] = True
        return result
    sizes = {target: tree_size_bytes(target) for target in targets}
    result["scratch_bytes"] = sum(sizes.values())
    if budget_bytes is not None and result["scratch_bytes"] > budget_bytes:
        result["scratch_warning"] = (
            f"run scratch for {name} is {result['scratch_bytes']} bytes, "
            f"above the {budget_bytes} byte budget"
        )
    failures = []
    for target in targets:
        size = sizes[target]
        try:
            shutil.rmtree(target)
        except OSError as exc:
            failures.append(f"{target}: {exc}")
            continue
        result["scratch_removed_paths"].append({"path": str(target), "bytes": size})
    result["scratch_removed"] = not failures
    result["scratch_withheld"] = "; ".join(failures)
    return result


#: The variable an omp worker reads its agent store from, and the file in that
#: store naming the providers it sends requests to.
_OMP_AGENT_STORE_VARIABLE = "PI_CODING_AGENT_DIR"
_OMP_MODELS_FILE = "models.yml"


def _attribute_omp_requests(
    agent_store: str | None, *, run_id: str, coordinator_session: str
) -> bool:
    """Name the run and its coordinator on every request an omp worker sends.

    The lane's router divides its slots between sessions and sizes them from
    the requests each live run makes, and it can only count a request that
    says which run and session it belongs to. An omp worker reads its providers
    from the model file in its own agent store, which accepts request headers
    per provider, so the two names are written there. The store is the run's
    own copy; a store that is absent or unreadable is left as it is, because a
    worker that cannot be attributed must still be able to start.

    Returns whether the file was rewritten.
    """
    if not agent_store or not run_id:
        return False
    path = Path(agent_store) / _OMP_MODELS_FILE
    if path.is_symlink():
        return False
    try:
        import yaml

        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - an unreadable store starts unattributed
        return False
    providers = document.get("providers") if isinstance(document, dict) else None
    if not isinstance(providers, dict):
        return False
    attribution = {
        "X-Reckon-Run-Id": run_id,
        "X-Reckon-Session": coordinator_session,
    }
    changed = False
    for provider in providers.values():
        if not isinstance(provider, dict):
            continue
        held = provider.get("headers")
        headers = dict(held) if isinstance(held, dict) else {}
        headers.update(attribution)
        provider["headers"] = headers
        changed = True
    if not changed:
        return False
    try:
        path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    except OSError:
        return False
    return True


def coordinator_session(record: Mapping[str, Any]) -> str:
    """The coordinator session a run's record names, or ``""`` when it names none.

    The one read of that key: the launch takes the session from the pointer it
    read, and every caller that reaches it — a first launch, a resume, a lane
    change — goes through here, so a change to where the record keeps it lands
    once rather than in each composed environment.
    """
    return str(record.get("session") or "")


def _worker_runtime_environment(
    environment: Mapping[str, str] | None,
    *,
    run_id: str,
    manifest_path: str,
    attempt_started_at: str,
    coordinator_session: str,
    claude_headers: bool,
    placed_step: bool = False,
    omp_headers: bool = False,
) -> dict[str, str]:
    """Add one attempt's identity to the environment inherited by its worker.

    The worker's scratch directory is created where the worker runs, never on
    the host that composed the launch: a placed worker's ``TMPDIR`` is made by
    the step's own node before the fence is exec'd (see
    :func:`step_node_directories`), so a dispatch on the fleet node writes no
    run scratch on the fleet node's own disk. A worker that runs as a child of
    the launcher is on this host already, so its directory is made here.
    """
    runtime = dict(environment or {})
    runtime.update(
        {
            "RECKON_RUN_ID": run_id,
            "RECKON_MANIFEST": manifest_path,
            "RECKON_ATTEMPT_STARTED_AT": attempt_started_at,
        }
    )
    if coordinator_session:
        runtime["RECKON_SESSION_ID"] = coordinator_session
    if run_id:
        runtime["TMPDIR"] = (
            str(worker_scratch_dir(run_id))
            if placed_step
            else str(ensure_worker_scratch(run_id))
        )
    if claude_headers:
        inherited = str(
            runtime.get("ANTHROPIC_CUSTOM_HEADERS")
            or os.environ.get("ANTHROPIC_CUSTOM_HEADERS")
            or ""
        ).rstrip("\n")
        attribution = (
            f"X-Reckon-Run-Id: {run_id}\nX-Reckon-Session: {coordinator_session}"
        )
        runtime["ANTHROPIC_CUSTOM_HEADERS"] = (
            f"{inherited}\n{attribution}" if inherited else attribution
        )
    if omp_headers:
        _attribute_omp_requests(
            runtime.get(_OMP_AGENT_STORE_VARIABLE),
            run_id=run_id,
            coordinator_session=coordinator_session,
        )
    return runtime


def _worker_runtime_plan(
    plan: _backends.LaunchPlan,
    *,
    run_id: str,
    manifest_path: str,
    attempt_started_at: str,
    coordinator_session: str,
) -> _backends.LaunchPlan:
    """Return a launch plan carrying the current run and attempt identity."""
    return dataclasses.replace(
        plan,
        environment=_worker_runtime_environment(
            plan.environment,
            run_id=run_id,
            manifest_path=manifest_path,
            attempt_started_at=attempt_started_at,
            coordinator_session=coordinator_session,
            claude_headers=plan.dialect == "claude",
            placed_step=argv_uses_step(plan.argv),
            omp_headers=plan.dialect == "omp",
        ),
    )


def _worker_process_environment(
    environment: Mapping[str, str] | None, *, dialect: str
) -> dict[str, str]:
    """Merge worker launch state without inheriting service pass ownership."""
    merged = {**os.environ, **(environment or {})}
    merged.pop("RECKON_SERVICE_PASS_PATH", None)
    if dialect != "claude":
        merged.pop("ANTHROPIC_CUSTOM_HEADERS", None)
    return merged


def harness_command_index(argv: Any) -> int:
    """Position of a launch argv's harness command.

    A fenced launch is ``<fence> <binds...> -- <harness> ...``, so the harness is
    the first token behind the fence's own ``--`` separator, searched for only
    after the fence element because the fence element is what distinguishes a
    composition from a bare argv. An argv whose first element is not the fence
    binary is not fenced, and its harness is its own first element at index 0.

    Read by the composed-plan rewrite and by the pre-flight resolution, so the
    two cannot disagree about which token is the backend.
    """
    if not isinstance(argv, (list, tuple)) or not argv:
        return 0
    if Path(str(argv[0])).name != _backends.FENCE_BINARY:
        return 0
    if "--" not in argv[1:]:
        return 0
    return argv.index("--", 1) + 1


def _unresolved_backend_command(
    binary: str, searched: str, declared: Iterable[str] = ()
) -> str:
    """The one refusal an unresolvable backend command produces.

    The declared search path is named separately from the PATH string it was
    appended to, so a reader sees which directories came from the launcher's
    own environment and which came from the flight layer's declaration.
    """
    if declared:
        return (
            f"backend command {binary!r} cannot be resolved on the PATH this "
            f"launch would search: {searched} — nor on the backend search path "
            f"the flight layer declares: {os.pathsep.join(declared)} — install "
            "it or add its directory to PATH, then retry; nothing has been "
            "launched"
        )
    return (
        f"backend command {binary!r} cannot be resolved on the PATH this "
        f"launch would search: {searched} — install it or add its directory "
        "to PATH, then retry; nothing has been launched"
    )


def preflight_launch_command(
    backend_name: str,
    backend: Mapping[str, Any],
    *,
    fence: bool,
    facts: Any | None = None,
) -> str:
    """Resolve a backend's harness command before its plan is composed.

    Composing the plan seeds the run's own harness home, so a refusal that
    waited for the composed argv would leave a half-written run behind on a
    resume and a run directory behind on a dispatch. The harness's position is
    read through the same helper the composed-plan rewrite uses, so the
    pre-flight and that rewrite cannot disagree about which token is the
    backend. Returns the absolute command, or raises
    :class:`LaunchResolutionError`.

    A backend naming no command returns empty rather than refusing here, so the
    missing-command refusal stays where it belongs — at composition, which
    knows the launch kind.
    """
    from reckon.flight import expand_backend_environment

    command = str(backend.get("command") or "")
    if not command:
        return ""
    # The shape the composed launch will name: the harness alone when unfenced,
    # and behind the harness offset by the fence and its separator when fenced.
    # The binds the fence inserts between are irrelevant to the position, which
    # the helper reads from the fence element and the first separator after it.
    shape = [command] if not fence else [_backends.FENCE_BINARY, "--", command]
    binary = shape[harness_command_index(shape)]
    environment = expand_backend_environment(backend_name, backend)
    searched = launch_search_path(environment, facts=facts, backend=backend)
    resolved = shutil.which(binary, path=searched) if binary else None
    if not resolved:
        raise LaunchResolutionError(
            _unresolved_backend_command(
                binary, searched, declared_backend_search_path(backend)
            )
        )
    return os.path.abspath(resolved)


def resolve_launch_executable(
    plan: _backends.LaunchPlan,
    *,
    environment: Mapping[str, str] | None = None,
    facts: Any | None = None,
    backend: Mapping[str, Any] | None = None,
) -> _backends.LaunchPlan:
    """Return the plan with the backend's own binary replaced by an absolute path.

    The launch inherits the PATH of whoever started it, so a watcher armed
    without the backend directory execs a bare name, dies at exec and leaves an
    empty stream that reads as a worker turn. Resolving at plan construction
    makes the launch either runnable or an explicit refusal, and the refusal
    names the binary and the PATH that was searched so the repair is a command
    rather than an investigation.

    A fenced composition's first element is the fence binary, not the backend:
    the harness is the command behind the fence's ``--`` separator. Resolving
    the first element would resolve the fence itself, and the fence binary is
    present on every host able to launch at all, so a missing backend would be
    accepted and the launch would die behind the fence with nothing naming why.
    The fence element is therefore never taken as the backend.

    ``environment`` is the overlay the launch will run with; absent, the launch's
    own environment is used, which is what every construction site passes. The
    declared search directories are the ones the plan resolved when it was
    built, so a directory a project layer declares reaches this read without the
    flight layers being resolved a second time. ``backend`` is the resolved
    backend entry a direct caller may hold for a plan built without that field.
    """
    selected_environment = plan.environment if environment is None else environment
    declared = (
        list(plan.backend_search_path)
        if plan.backend_search_path
        else declared_backend_search_path(backend)
        if backend is not None
        else _declared_search_path_for_backend_name(plan.backend)
    )
    searched = launch_search_path(
        selected_environment,
        facts=facts,
        search_directories=declared,
    )
    element = harness_command_index(plan.argv)
    binary = str(plan.argv[element]) if element < len(plan.argv) else ""
    resolved = shutil.which(binary, path=searched) if binary else None
    if not resolved:
        raise LaunchResolutionError(
            _unresolved_backend_command(binary, searched, declared)
        )
    # Absolute, not canonical: a launcher installed as ``bin/codex`` symlinked
    # to ``codex.js`` must still be exec'd under the name the launch was
    # configured with, because that name is how the command's dialect is
    # selected and how the run records what it ran.
    resolved = os.path.abspath(resolved)
    argv = list(plan.argv)
    argv[element] = resolved
    return dataclasses.replace(plan, argv=argv)


# The node-local directories a placed step creates before it execs the fence,
# separated by os.pathsep. The fence binds node-local paths by source, and the
# launch is composed on whichever host dispatched it, which need not be the
# node the step lands on, so the sources are created where the step runs.
STEP_NODE_DIRS_ENV = "RECKON_STEP_NODE_DIRS"

# The roots whose contents belong to one node: its own /tmp and its RAM-backed
# /dev/shm. A bind source beneath either exists only on the host that made it.
NODE_LOCAL_SHM_ROOT = Path("/dev/shm")

_FENCE_BIND_FLAGS = ("--bind", "--ro-bind", "--dev-bind")

_STEP_TASK_WRAPPER = (
    f'if [ -n "${{{STEP_NODE_DIRS_ENV}:-}}" ]; then '
    f"(set -f; IFS=:; mkdir -p -- ${STEP_NODE_DIRS_ENV}) || exit 1; fi && "
    "start=$(awk '{print $22}' \"/proc/$$/stat\") && "
    'printf "%s %s %s %s\\n" "$SLURM_JOB_ID" "$SLURM_STEP_ID" "$$" "$start" '
    '> "$RECKON_STEP_RECORD" && '
    # A node that only runs steps never launches a worker, so this is the one
    # moment it can settle the scratch copies earlier runs left on it. The
    # pass is best-effort: a step must start whatever the state of the temp
    # tree, so a failure here is swallowed rather than allowed to end the step.
    "("
    + shlex.quote(sys.executable)
    + " -c "
    + shlex.quote(
        "from reckon.crew.gc import settle_run_scratch; settle_run_scratch(apply=True)"
    )
    # Its report goes to the step's stderr, never to stdout, which carries the
    # worker's own stream; a failure is then on record instead of discarded.
    + " 1>&2 || true) && "
    'exec "$@"'
)


def step_node_directories(
    argv: Iterable[str], *, expected: Iterable[str | Path] = ()
) -> list[str]:
    """The node-local directory bind sources a placed step must find on its node.

    Read from the fence's own bind triples, up to its ``--`` separator: every
    source beneath the node's ``/tmp`` or ``/dev/shm`` that is a directory on
    the composing host. A file or socket source is left out, so the step never
    turns one into a directory, and a source that is a node-local root itself
    exists on every node and is left out too.

    ``expected`` names sources the launch knows are directories by
    construction but that this host has deliberately not created — the run's
    own scratch directory, which belongs to the node that runs the worker
    rather than to the host that composed the launch. They are kept whether or
    not they exist here, because the step's wrapper makes each one's parent
    chain on the node before the fence is exec'd; without that, a placed worker
    would be the only launch whose scratch directory nobody creates.
    """
    from reckon import _worker_fence

    roots = (Path(_worker_fence.NODE_TMP_ROOT), NODE_LOCAL_SHM_ROOT)
    by_construction = {str(Path(raw)) for raw in expected if raw}
    words = [str(word) for word in argv]
    try:
        start = next(
            index
            for index, word in enumerate(words)
            if Path(word).name == _backends.FENCE_BINARY
        )
    except StopIteration:
        return []
    found: list[str] = []
    index = start + 1
    while index < len(words) and words[index] != "--":
        if words[index] in _FENCE_BIND_FLAGS and index + 2 < len(words):
            source = Path(words[index + 1])
            if (
                any(source != root and source.is_relative_to(root) for root in roots)
                and (source.is_dir() or str(source) in by_construction)
                and str(source) not in found
            ):
                found.append(str(source))
            index += 3
            continue
        index += 1
    return found


def step_launch_environment(
    environment: Mapping[str, str],
    argv: Iterable[str],
    *,
    run_directory: str | Path,
) -> dict[str, str]:
    """The environment a placed step's worker is launched with.

    A step's worker runs on the node the allocation is held on, not on the host
    that composes the launch, so two facts have to reach the step's own wrapper
    rather than the composer's disk: the record it writes its scheduler identity
    to, which a stop addresses the task through, and the node-local directories
    it creates before the fence is exec'd — among them the run's own scratch
    directory, which the composing host deliberately does not create and the
    fence grants anyway (see
    :func:`reckon._worker_fence.worker_scratch_write_roots`). Composed here, in
    one function, so the wiring that names the scratch is exercised by the same
    call a launch makes and cannot be dropped unnoticed.

    A launch that is not a step is returned unchanged: it runs on this host, and
    that launch is what makes its own scratch directory.
    """
    staged = dict(environment or {})
    if not argv_uses_step(argv):
        return staged
    step_record = Path(str(run_directory)) / "step-task.txt"
    step_record.unlink(missing_ok=True)
    staged["RECKON_STEP_RECORD"] = str(step_record)
    node_directories = step_node_directories(argv, expected=(staged.get("TMPDIR", ""),))
    if node_directories:
        staged[STEP_NODE_DIRS_ENV] = os.pathsep.join(node_directories)
    return staged


def apply_backend_placement(
    plan: _backends.LaunchPlan,
    backend: Mapping[str, Any],
    project: str | None = None,
    *,
    run_id: str | None = None,
    time_budget: str | None = None,
) -> _backends.LaunchPlan:
    """Prefix an already-resolved launch with its backend's declared placement.

    The resolved argv is carried through unchanged behind the scheduler
    invocation, so the absolute executable, the environment, and the stdin,
    stdout and stderr paths the launch was built with are the ones that run.
    The scheduler executable is resolved against the same PATH the launch
    searches, because an unresolvable wrapper would die at exec and leave an
    empty stream that reads as a worker turn — the failure the launch resolution
    above exists to turn into an explicit refusal.

    A backend declaring no placement is returned untouched, which is what keeps
    an undeclared backend launching as a child of the coordinator exactly as it
    does today.
    """
    from reckon import flight

    placement = flight.placement_for(backend)
    if placement is None:
        return plan
    searched = launch_search_path(
        plan.environment, search_directories=plan.backend_search_path
    )
    scheduler = str(placement["scheduler"])
    found = shutil.which(scheduler, path=searched)
    if not found:
        raise LaunchResolutionError(
            f"the declared placement names scheduler {scheduler!r}, which cannot "
            f"be resolved on the PATH this launch would search: {searched} — "
            "install it or add its directory to PATH, then retry; nothing has "
            "been launched"
        )
    from reckon.crew import placement as placement_module

    options = [str(item) for item in placement.get("options") or ()]
    # A step whose declared memory is past the allocation's ceiling cannot sit
    # beside the sessions, so it is placed as a job of its own on a debug
    # partition rather than inside the shared reservation. The declaration is
    # read from the placement's own options, so no second key carries it, and a
    # placement naming none stays in the allocation at the default bound.
    unresolved = placement_module.unresolved_memory_declaration(options)
    if unresolved is not None:
        raise LaunchResolutionError(
            f"the placement declares {unresolved}, whose total cannot be read: "
            "a per-task figure is multiplied by the placement's own task count, "
            "so state --cpus-per-task beside it or declare the step's whole "
            "bound with --mem — nothing has been launched"
        )
    declared = placement_module.declared_memory_gb(options)
    if declared is not None and placement_module.step_memory_above_ceiling(declared):
        # The step client is the one already resolved above, asked for an
        # allocation of its own: with the held allocation's identity removed
        # from the environment it is no longer a step of the fleet job, so its
        # partition and its bound are the ones stated here. Its standard
        # streams are the plan's, so a worker placed this way reports as any
        # other does rather than into a batch output file — and the prompt the
        # dialect writes to stdin is left on the plan, because srun forwards
        # stdin to its one task exactly as a step of the allocation does.
        return dataclasses.replace(
            plan,
            argv=[
                os.path.abspath(found),
                *placement_module.own_job_prefix(
                    plan.argv,
                    memory_gb=declared,
                    partition=str(
                        placement.get("partition")
                        or placement_module.RESERVATION_PARTITION
                    ),
                    time_limit=placement_module.debug_job_time_limit(time_budget),
                    job_name=run_id or None,
                ),
            ],
            environment=placement_module.without_slurm_job_identity(plan.environment),
        )
    # The one shared reservation, which any project's dispatch resolves: a
    # worker placed into it runs where it was sized to and is counted against
    # the roster that admits it.
    reservation = placement_module.read_reservation(project)
    step_placed = bool(reservation and placement_module.reservation_alive(reservation))
    if step_placed:
        # A step runs its scratch on the reservation's node, so that node's
        # published reading gates the launch exactly as the fleet node's gates
        # admission. Raised here, before any argv is composed, so a dispatch
        # that asked for this launch can queue the request under the same
        # verdict rather than start a worker the node has no room for.
        disk_hold = placement_module.reservation_node_disk_hold(reservation)
        if disk_hold is not None:
            raise placement_module.ReservationDiskHeld(disk_hold)
        # The reservation is held and its job id is published, so this worker
        # runs inside it as an overlapping step rather than as an allocation of
        # its own. The id is resolved from the shared state rather than taken on
        # the command line, which is what makes one reservation shared by every
        # session instead of one per dispatcher.
        prefix = [
            os.path.abspath(found),
            *placement_module.step_prefix(
                str(reservation["job_id"]),
                [*placement_module.step_cpu_options(reservation, options), *options],
            ),
        ]
        if run_id:
            prefix.append(f"--job-name={run_id}")
    else:
        prefix = [os.path.abspath(found), *options]
    if step_placed:
        # The shell is the step task until it execs the sandbox. Its pid and
        # Slurm identity are written before the worker starts, so a stop can
        # address the task while the local srun client remains alive.
        task = [
            "/bin/sh",
            "-c",
            _STEP_TASK_WRAPPER,
            "sh",
            *plan.argv,
        ]
        return dataclasses.replace(plan, argv=[*prefix, *task])
    return dataclasses.replace(plan, argv=[*prefix, *plan.argv])


def _placement_hold_payload(result: Mapping[str, Any]) -> dict[str, Any]:
    """The hold's report as a dispatch payload carries it.

    A session that arms the reservation through a dispatch reads the run's
    record, not the ensure's return value, so what the hold states about the
    roster cap — its reach, and which projects' placed runs it counts right now
    — is copied onto the payload where that session reads it. The job id and
    the reason are carried beside it so a reader can tell an allocation this
    dispatch minted from one it joined.
    """
    return {
        "job_id": result.get("job_id"),
        "reason": result.get("reason"),
        "detail": result.get("detail"),
        "roster_reach": result.get("roster_reach"),
    }


def resolve_backend_placement(
    plan: _backends.LaunchPlan,
    backend: Mapping[str, Any],
    project: str | None = None,
    *,
    payload: dict[str, Any] | None = None,
) -> _backends.LaunchPlan:
    """Hold or join the shared reservation, then place the launch inside it.

    A dispatch declaring a placement runs inside the one allocation every worker
    of the host shares. The declared wrapping on its own prefixes a bare step
    client, which carries no job id and publishes nothing for the next dispatch
    to find, so every dispatch mints an allocation of its own; the ensure is
    reached instead so the allocation is created once, by whichever dispatch
    arrives first, and every later dispatch joins it. ``ensure_reservation``
    decides on the liveness probe under a cross-process lock and starts nothing
    when a live reservation is already held, which is what makes a dispatch that
    finds one — or that races another — join the allocation rather than mint a
    second beside it.

    The ensure's result is kept rather than discarded: when a ``payload`` is
    given, the hold's reach statement is carried on it under
    ``placement_reservation``, because dispatch is how most sessions arm the
    reservation and the run's record is the only report they read.

    A backend declaring no placement runs outside any reservation, so it is
    returned untouched: nothing is held and the scheduler is not asked after.
    """
    from reckon import flight

    if flight.placement_for(backend) is None:
        return plan
    from reckon.crew import placement as placement_module

    hold = placement_module.ensure_reservation(project=project)
    if payload is not None:
        payload["placement_reservation"] = _placement_hold_payload(hold)
    return apply_backend_placement(
        plan,
        backend,
        project,
        run_id=str(payload.get("run_id") or "") if payload else None,
        time_budget=_declared_time_budget(payload),
    )


def _declared_time_budget(payload: Mapping[str, Any] | None) -> str | None:
    """The budget the run's own record carries, when a dispatch supplied one.

    A worker placed as a job of its own is submitted under the run's budget
    rather than an invented one, and the budget is read from the record the
    dispatch already keeps rather than from a second declaration.
    """
    if not payload:
        return None
    node = payload.get("node")
    declared = node.get("time_budget") if isinstance(node, Mapping) else None
    return str(declared) if declared else None


# How long a declared job-id probe is given to answer, and how many times it is
# retried. The scheduler assigns the identifier as the job is admitted, so a
# probe read in the same instant as the spawn can precede the assignment.
_PLACEMENT_PROBE_TIMEOUT_SECONDS = 10
_PLACEMENT_PROBE_ATTEMPTS = 3


def placement_job_id(
    placement: Mapping[str, Any] | None,
    *,
    run_id: str,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[str | None, str]:
    """Ask the scheduler which job a placed launch became.

    Returns the identifier and a status naming what happened, because a
    placement that reaches a job always identifies it while one that cannot
    must say so rather than record a fabricated id. ``{run}`` in the probe
    argument vector is replaced by the run id, which is how a probe addresses
    the job it is asking about without reckon knowing any scheduler's own
    vocabulary.
    """
    if not placement:
        return None, "no-placement"
    probe = placement.get("job_id_probe")
    if not probe:
        return None, "no-probe-declared"
    argv = [str(token).replace("{run}", run_id) for token in probe]
    run = runner or subprocess.run
    last = ""
    for attempt in range(_PLACEMENT_PROBE_ATTEMPTS):
        try:
            completed = run(
                argv,
                capture_output=True,
                text=True,
                timeout=_PLACEMENT_PROBE_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            last = f"probe failed to run — {exc}"
        else:
            for token in str(completed.stdout or "").split():
                if token.isdigit():
                    return token, "recorded"
            last = f"probe answered no identifier (exit {completed.returncode})"
        if attempt + 1 < _PLACEMENT_PROBE_ATTEMPTS:
            time.sleep(1.0)
    return None, last or "probe answered no identifier"


def assert_routable_backends_resolvable(
    project: str,
    config: Mapping[str, Any],
) -> list[dict[str, str]]:
    """Refuse when any backend this project can route to has no executable.

    A watcher that cannot resolve a backend it may be asked to lift is a
    watcher that reads as armed and silently loses every park it lifts, so the
    check runs before the registration is taken rather than at the first lift.
    """
    resolved: list[dict[str, str]] = []
    from reckon import flight

    for name in sorted((config.get("backends") or {}), key=str):
        backend = (config.get("backends") or {})[name] or {}
        if backend.get("launch") != "cli":
            continue
        command = str(backend.get("command") or "")
        if not command:
            continue
        environment = flight.expand_backend_environment(str(name), backend)
        path = launch_search_path(environment, backend=backend)
        found = shutil.which(command, path=path)
        if not found:
            raise LaunchResolutionError(
                f"project {project!r} routes to backend {name!r}: "
                + _unresolved_backend_command(
                    command,
                    path,
                    declared_backend_search_path(backend),
                )
                + "; the watcher is not armed"
            )
        resolved.append(
            {
                "backend": str(name),
                "command": command,
                "executable": os.path.abspath(found),
            }
        )
    return resolved


def _spawn(
    plan: _backends.LaunchPlan,
    *,
    log_path: Path,
    stderr_path: Path,
    prompt_path: Path,
) -> int:
    """Start one backend attempt, supervising continuations by run identity.

    Fresh dispatches already construct their supervisor before reaching this
    compatibility seam. The two callers that execute a later attempt name that
    attempt in its stream path: ``resume-*`` for a same-lane continuation and
    ``lane-change-*`` for a redispatch. Those attempts must leave through the
    same supervisor as the first one so the pointer names the supervisor and a
    worker exit is collected after the caller returns.

    Other callers retain the detached worker helper below. They are internal
    launch probes with no continuation identity; treating an arbitrary stream
    filename as a run attempt would make its parent directory into a run by
    accident.
    """
    _require_fleet_gate_open()
    stream_name = Path(log_path).name
    if stream_name.startswith(("resume-", "lane-change-")):
        directory = Path(log_path).parent
        record = read_pointer(directory.name)
        worktree = str(record.get("worktree") or "")
        return supervised_launch(
            plan,
            run_directory=directory,
            repo_root=Path(str(record.get("repo") or directory)),
            worktree=Path(worktree) if worktree else directory,
            log_path=Path(log_path),
            stderr_path=Path(stderr_path),
            prompt_path=Path(prompt_path),
        )
    return _spawn_detached_worker(
        plan,
        log_path=log_path,
        stderr_path=stderr_path,
        prompt_path=prompt_path,
    )


# bwrap refuses a launch whose read-only bind source cannot be found, naming
# the source in its refusal — one phrase when the source is gone before the
# mount is attempted, another when the kernel refuses it. The fence composes
# those binds from the paths that exist when it is built, and a writer that
# replaces a file by rename leaves the name missing for an instant, so a spawn
# landing in that instant dies before the worker starts while a launch a moment
# later would have begun normally. A spawn that meets this refusal is retried
# rather than recorded as a launch failure.
_VANISHED_BIND_REFUSAL_PHRASES = ("Can't bind mount", "Can't find source path")

# How long a freshly spawned worker is given to prove it started, and how often
# its stderr and its stream are looked at inside that window. The window is
# sized for a placed launch, whose child is the local scheduler client rather
# than the sandbox itself: the client stays alive while the step starts, so
# bwrap's refusal reaches the shared stderr seconds after the launch rather
# than in the instant a directly exec'd sandbox would take to refuse. A
# directly exec'd sandbox is covered too — it writes its refusal and exits well
# inside this window, as do the seconds a client takes to hand the step over.
# The watch ends early on either of two facts, so the window bounds only what it
# must: the launch's stream beginning, or the child's own exit. Thirty seconds
# is a floor rather than a comfortable margin against the four seconds a
# recorded placed launch took from launch to exit: what the window has to cover
# is the step start *before* that refusal, and a step start on a loaded host is
# exactly the interval a shorter window would return before. A child that exits
# inside the window is collected as a launch failure, so the window is counted
# from before each try's own spawn (see
# :func:`_died_over_a_vanished_bind_source`): a child whose life is the window
# itself then outlives it, rather than being read as the launch's failure at the
# window's last poll.
SANDBOX_STARTUP_WINDOW_SECONDS = 30.0
VANISHED_BIND_STARTUP_POLL_SECONDS = 0.01


def _read_text_or_empty(path: Path) -> str:
    """A path's text, or empty when it is absent or unreadable."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _stream_began(path: Path | None) -> bool:
    """Whether a launch's stream has begun, however little it has written.

    A launch that wrote its first byte reached the worker's own machinery
    whatever it does afterwards, so the stream beginning is what ends the
    startup watch early on the healthy path. It is also the fact that decides
    whether a reap has anything to explain: a stream with a turn in it says the
    worker reached its model, so the exit is not a launch that never started.

    This function is the one owner of that fact, and the launcher and the watch
    both ask it rather than reading the stream's size for themselves. A stream
    that was never created counts as one that has not begun, which is the same
    answer either caller needs for a run whose log was never opened.
    """
    if path is None:
        return False
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def _read_only_bind_sources(argv: Iterable[str]) -> list[str]:
    """The read-only bind sources a launch argv would mount."""
    words = list(argv)
    sources: list[str] = []
    for index, word in enumerate(words):
        if str(word) == "--ro-bind" and index + 2 < len(words):
            sources.append(str(words[index + 1]))
    return sources


def _refusal_names_a_bind_source(refusal: str, sources: Iterable[str]) -> bool:
    """Whether bwrap's refusal is the missing-source one for this launch."""
    if not any(phrase in refusal for phrase in _VANISHED_BIND_REFUSAL_PHRASES):
        return False
    return any(source and source in refusal for source in sources)


def _died_over_a_vanished_bind_source(
    process: subprocess.Popen,
    *,
    argv: Iterable[str],
    stderr_path: Path,
    log_path: Path | None = None,
    started: float | None = None,
) -> bool:
    """Whether a just-spawned worker refused over a missing bind source.

    The refusal is read from the launch's own stderr rather than inferred from
    the child's exit, because a placed launch's child is the local scheduler
    client: it stays alive while the step starts, so a sandbox that refuses the
    mount seconds in does not end it, and the refusal is the only record of the
    failure until the client reports the step's own exit. The watch therefore
    runs the window out and ends early on the first of two facts:

    * the launch's stream has begun, which says the worker reached its turn, so
      whatever its stderr holds is that turn's own output rather than a refusal
      of the mount — the sandbox refuses before the worker ever writes;
    * the child exited, whose stderr decides the answer: a refusal naming a
      read-only bind source this launch would mount is the failure the retry
      exists for.

    A try is dead only once its child has exited. Reading the refusal on its own
    would answer for a child that is merely still running — a stream that had
    not opened yet is not the same fact as a worker that never started — and the
    retry collects a dead try by waiting on it, so the launch would stop in a
    worker that is doing its work. A child that cannot be polled at all offers
    nothing but the refusal already written, and is left alone for the same
    reason. A launch that reaches the end of the window with neither fact is
    left running: the answer is no, and the caller keeps the child it spawned.

    The window is counted from ``started`` when a caller names one, and from now
    otherwise. A retry names the moment its try began, before the spawn, because
    the window is the try's and not the child's: a child whose own life is
    exactly the window then outlives it, so it is left running rather than
    collected at the window's last poll and written into the launch's failure
    record as a worker that never started.
    """
    sources = _read_only_bind_sources(argv)
    if not sources:
        return False
    poll = getattr(process, "poll", None)
    if poll is None:
        return False
    began = time.monotonic() if started is None else started
    deadline = began + SANDBOX_STARTUP_WINDOW_SECONDS
    while True:
        if _stream_began(log_path):
            return False
        if poll() is not None:
            return _refusal_names_a_bind_source(
                _read_text_or_empty(stderr_path), sources
            )
        if time.monotonic() >= deadline:
            return False
        time.sleep(VANISHED_BIND_STARTUP_POLL_SECONDS)


def _spawn_worker_retrying_a_vanished_bind(
    attempt: Callable[[], subprocess.Popen],
    *,
    argv: Iterable[str],
    stderr_path: Path,
    log_path: Path | None = None,
    on_spawn: Callable[[subprocess.Popen], None] | None = None,
) -> subprocess.Popen:
    """Spawn a worker, retrying while the fence's own bind source is missing.

    The retry is inside one attempt: a worker that starts on a later try is the
    attempt that launched, so nothing is recorded as a failure for the tries a
    momentary rename defeated. The tries are bounded by the constants the
    composition's own wait uses. The watch between tries keys on the refusal
    text in the launch's own stderr inside a window sized for a placed launch,
    so a step that reaches its refusal seconds in is retried as well as one that
    meets it at exec — see :func:`_died_over_a_vanished_bind_source`. The window
    is counted from before each try's spawn, so it bounds the try rather than
    the child: a healthy child of this launch that lives as long as the window
    is left running, not collected as a failure at the window's end.
    A spawn that failed for any other reason is returned at once for its caller
    to record as the launch failure it is.

    ``on_spawn`` is called with each successfully started process as soon as it
    exists, before the startup watch runs out its window. The worker a stop, a
    recovery sweep or any other reader reaches is the one the run's worker
    record names, so that record must be written while the worker is still
    inside the watch rather than after it — a worker whose whole life is shorter
    than the window would otherwise be recorded only once it is already gone.
    """
    started = time.monotonic()
    process = attempt()
    if on_spawn is not None:
        on_spawn(process)
    tries = 1
    limit = max(1, _backends.PROTECTED_BIND_WAIT_ATTEMPTS)
    while _died_over_a_vanished_bind_source(
        process, argv=argv, stderr_path=stderr_path, log_path=log_path, started=started
    ):
        # Observe the final startup exit even when no further try is allowed,
        # so the caller can record exhaustion without waiting for a reaper.
        if tries >= limit:
            break
        # Only an exited try is dead, and the watch answers for nothing else:
        # a child still running is the launch, so the retry keeps it rather
        # than waiting on work that is under way.
        if process.poll() is None:
            break
        # The dead try is reaped here so it cannot be mistaken later for the
        # worker's own exit by whoever collects the run's children.
        process.wait()
        time.sleep(_backends.PROTECTED_BIND_WAIT_INTERVAL_SECONDS)
        tries += 1
        started = time.monotonic()
        process = attempt()
        if on_spawn is not None:
            on_spawn(process)
    return process


def _spawn_detached_worker(
    plan: _backends.LaunchPlan,
    *,
    log_path: Path,
    stderr_path: Path,
    prompt_path: Path,
) -> int:
    """Start a backend process detached, with its event stream landing on disk.

    The prompt is fed from a file rather than a pipe so the caller never blocks
    on a full pipe buffer, and so the exact prompt stays recoverable beside the
    stream it produced. ``start_new_session`` detaches the worker from the
    caller's process group: a dispatching agent that ends its turn must not take
    its workers down with it.

    Every launched pid is registered with the reaper, which owns the wait the
    caller will never get around to making. The worker is still the caller's
    child — it has to be, for the pid to mean anything — but it is a child the
    caller does not owe a wait on.
    """
    argv = [str(word) for word in plan.argv]

    def attempt() -> subprocess.Popen:
        with (
            open(prompt_path, "rb") as stdin,
            open(log_path, "wb") as stdout,
            open(stderr_path, "wb") as stderr,
        ):
            return subprocess.Popen(
                argv,
                cwd=plan.cwd,
                env=_worker_process_environment(
                    plan.environment,
                    dialect=plan.dialect,
                ),
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            )

    process = _spawn_worker_retrying_a_vanished_bind(
        attempt,
        argv=argv,
        stderr_path=Path(stderr_path),
        log_path=Path(log_path),
    )
    # A detached worker takes the same place in the job's OOM ordering as a
    # supervised one: above every service, so the kernel reaches for it first.
    oom_priority.claim_worker(process.pid)
    launched = _launched_worker_record(plan, log_path, stderr_path)
    # A poll of a child that has already exited collects its status, and the
    # retry's startup check polls the child. A worker that died inside that
    # window is therefore no longer waitable: registering the pid would hand
    # the reaper a child it cannot wait, and both the failure record and the
    # registered pid would be lost. The exit the check collected is recorded
    # here exactly as a reap would record it.
    exit_status = getattr(process, "returncode", None)
    if exit_status is not None:
        if launched is not None:
            _record_launch_failure(launched, exit_status=exit_status)
        _release_in_flight_dispatch(log_path)
        return process.pid
    _release_in_flight_dispatch(log_path)
    with _LAUNCHED_WORKERS_LOCK:
        _LAUNCHED_WORKERS.add(process.pid)
        _LAUNCHED_WORKER_PROCESSES[process.pid] = process
        if launched is not None:
            _LAUNCHED_WORKER_RUNS[process.pid] = launched
    _LAUNCHED_WORKERS_WAKE.set()
    _ensure_launched_worker_reaper()
    return process.pid


# ── The per-run supervisor ──────────────────────────────────────────────────
#
# Dispatch must return as soon as a worker exists, but two things must happen
# after it returns and neither can be left to a process that is gone: the
# boundary tree snapshot — a walk whose cost grows with the repository's
# worktree count — and collecting the worker's exit, which a reparented worker
# hands to init and reckon never sees. Both move to one small process, started
# per run in its own session, that outlives the dispatch command. Dispatch
# writes the run's pointer naming that process and exits; the supervisor takes
# the snapshot, spawns the worker, waits on it and writes the exit to the run
# directory, then exits itself.
#
# The supervisor never writes the pointer and never creates the run directory.
# Everything it produces lands beside the worker's stream under the run
# directory, so a discard that removes only the pointer leaves the exit record
# findable, and a discard that removes the whole directory drops the write
# rather than bringing the run back.
SUPERVISOR_SPEC_NAME = "supervisor.json"
TREE_SNAPSHOT_NAME = "tree-snapshot.json"
WORKER_RECORD_NAME = "worker.json"
EXIT_RECORD_NAME = "exit.json"
ATTEMPT_RECORD_NAME = "attempt.json"
REVIEW_FILED_RECORD_NAME = "review-filed.json"

# The argv token that runs this module as the per-run supervisor. Named with
# underscores so it can never collide with a real crew subcommand.
SUPERVISOR_ENTRY = "__supervise__"


def _supervisor_write(path: Path, payload: Mapping[str, Any]) -> bool:
    """Write JSON into a run directory without ever creating that directory.

    The run directory is the supervisor's only durable home, and it may be
    removed while the supervisor is mid-run — a discard takes it. A write that
    recreated the directory would bring a discarded run back into existence, so
    a write whose directory has gone is dropped and reported by its return
    value rather than by raising.
    """
    if not path.parent.is_dir():
        return False
    try:
        _store.write_json_atomically(path, payload, create_parents=False)
    except OSError:
        return False
    return True


def _stream_record_facts(paths: Iterable[Path]) -> tuple[int, Any]:
    """Count a run's stream records and name the newest one's type.

    Streams arrive newest write first, so the newest record is the last
    parseable line of the first stream that holds any. A line that is not a
    JSON object is not a record, so a truncated tail cannot masquerade as one.
    """
    total = 0
    newest_type: Any = None
    for path in paths:
        try:
            handle = path.open(encoding="utf-8", errors="replace")
        except OSError:
            continue
        count = 0
        last_type: Any = None
        with handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    event = json.loads(text)
                except (TypeError, ValueError):
                    continue
                if not isinstance(event, Mapping):
                    continue
                count += 1
                last_type = event.get("type")
        total += count
        if count and newest_type is None:
            newest_type = last_type
    return total, newest_type


def _attempt_artifact_path(run_directory: Path, name: str, attempt: int) -> Path:
    """Return the immutable path carrying one attempt's worker or exit record."""
    return run_directory / f"attempt-{attempt}-{name}"


def _free_attempt_number(run_directory: Path, name: str, attempt: int) -> int:
    """The first attempt number at or above ``attempt`` with no receipt yet.

    An admitted relaunch keeps the request's run id, so it arrives carrying the
    attempt number its predecessor had. Writing its receipt at that number would
    overwrite the record of how the earlier attempt ended, which is the only
    account of it — the canonical ``exit.json`` is cleared before every launch.
    The receipt therefore takes its own number and every attempt keeps its own.
    """
    number = max(1, attempt)
    while _attempt_artifact_path(run_directory, name, number).exists():
        number += 1
    return number


def _live_worker_naming(reading: LivenessReading, record: Mapping[str, Any]) -> str:
    """How a launch refusal names the worker it found.

    Only the arm that read a pid this host probed as the worker's own carries
    one, so the refusal names that pid. The session walk found the worker by the
    session id it was started with and never read a pid, and a placed run's
    recorded pid belongs to the scheduler client: naming either of those as a
    pid sends a reader to a process that is not working the run, so each names
    the thing that was actually found instead. A placed run whose scheduler
    could not be asked has no liveness to report and says so, because the only
    pid the record holds is the client's.

    A run launched on another host reads no arm at all — this host cannot probe
    a pid it did not issue — so the record itself supplies what the reading
    cannot: the host that issued the pid, and the pid it recorded. The reader
    is sent to the machine that can answer for it rather than left with an
    unnamed process.
    """
    from reckon.crew.recovery_liveness import _record_is_known_foreign

    if _record_is_known_foreign(record):
        host = str(record.get("launcher_host"))
        pid = record.get("pid")
        if pid is not None:
            return f"launched on host {host}, pid {pid}"
        return f"launched on host {host}"
    if reading.arm == LIVENESS_PLACED:
        job = f"job {reading.job_id}" if reading.job_id else "a scheduler job"
        if reading.alive is None:
            return f"placed on {job}, liveness unknown"
        return job
    if reading.pid is not None:
        return f"pid {reading.pid}"
    if reading.session_id:
        return f"session {reading.session_id}"
    return "an unrecorded process"


def _live_worker_refusal(
    run_id: str,
    reading: LivenessReading,
    consequence: str,
    record: Mapping[str, Any],
) -> str:
    """The whole text of a launch refused over the holder it found.

    A placed run whose scheduler could not be queried has no observed worker,
    so the refusal says its liveness cannot be read rather than asserting one.
    A run launched on another host is in the same position for the same reason,
    and this host cannot observe the worker at all, so the refusal names where
    it runs and says what the reader can do about it: launch from that host, or
    stop the run there.
    """
    from reckon.crew.recovery_liveness import _record_is_known_foreign

    if reading.alive is None:
        head = "cannot read whether its worker is live"
    else:
        head = "still has a live worker"
    text = (
        f"run {run_id!r} {head} ({_live_worker_naming(reading, record)}): {consequence}"
    )
    if _record_is_known_foreign(record):
        text += f"; launch from {record.get('launcher_host')}, or stop the run there"
    return text


def _record_holds_a_worker(record: Mapping[str, Any]) -> bool:
    """Whether the record carries anything that says a worker was launched.

    The three things a launch leaves behind: the pointer's pid, the run's own
    worker record, and an attempt receipt filed under the run directory. A
    record with none of them has never launched, so the only liveness a placed
    record can offer it is the scheduler's silence.
    """
    from reckon.crew.recovery_wait import _run_directory

    if record.get("pid") is not None:
        return True
    directory = _run_directory(record)
    if (directory / WORKER_RECORD_NAME).exists():
        return True
    return any(directory.glob("attempt-*-worker.json")) or any(
        directory.glob("attempt-*-exit.json")
    )


#: The immutable receipts a retired attempt leaves in the run directory.
_ATTEMPT_RECEIPT_PATTERN = re.compile(r"^attempt-(\d+)-(?:worker|exit)\.json$")


def _retired_attempt_ended(record: Mapping[str, Any]) -> bool | None:
    """Whether the newest retired attempt is shown to have ended.

    A resume retires the canonical worker and exit records into ``attempt-N-*``
    before a launch guard runs, so while the replacement starts the only account
    of the attempt it replaces is those receipts. An exit receipt for the newest
    attempt is that attempt's own record that it ended. A worker receipt with no
    exit beside it is answered by the pid it names, through the same start-tick
    comparison :func:`runs.record_process_alive` owns, so a recycled pid is not
    read as the retired worker.

    A pid means nothing off the host that issued it, so a worker receipt for a
    run launched on another host is never probed against this host's process
    table: that probe answers about whatever local process now holds the
    number, and a dead local number is not the remote worker's end. Only the
    exit receipt, which travels with the shared run directory, shows a foreign
    attempt ended.

    None answers "no attempt receipts": the caller keeps the answer it gives a
    record holding no worker record at all.
    """
    from reckon.crew.recovery_liveness import _record_is_known_foreign
    from reckon.crew.recovery_wait import _run_directory

    directory = _run_directory(record)
    numbers = attempt_receipt_numbers(directory)
    if not numbers:
        return None
    attempt = numbers[-1]
    # The receipt must name this run: a foreign launch is freed only by the
    # attempt's own account of its end, never by a file standing where one goes.
    # Read through the module's one strict attempt-receipt reader, so this
    # reader and the launch guard cannot answer the same receipt differently.
    if _reserved_attempt_ended(directory, attempt):
        return True
    try:
        data = json.loads(
            (directory / f"attempt-{attempt}-worker.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return False
    if not isinstance(data, Mapping):
        return False
    if _record_is_known_foreign(record):
        return False
    return record_process_alive(data, process_alive) is False


def _launch_refused_by(record: Mapping[str, Any], reading: LivenessReading) -> bool:
    """Whether this reading is reason enough to refuse a second launch.

    An alive reading always is. A run whose liveness this host cannot read
    refuses only when the record holds a recorded worker that nothing has shown
    to be gone. Two things make liveness unreadable here: the run is placed and
    its scheduler could not be queried, so the pointer's pid names the scheduler
    client rather than the worker; or the run was launched on another host, so
    its pids are numbers this host's process table cannot answer for. Refusing
    on either keeps a second worker from starting beside a live one, which would
    write the same manifest from its own partial view.

    While the canonical worker record exists, that record answers: a record
    with no pointer pid, no worker record and no attempt receipt has never
    launched and is let through, and so is one whose worker record names a pid
    this host probes dead. A resume retires the canonical record before this
    read, so a launch that finds the attempt receipts and no canonical record
    reads the newest attempt's own receipts instead: an exit receipt, or a
    worker receipt whose pid this host probes dead, is that attempt shown to
    have ended and the launch proceeds. A retired worker receipt whose pid is
    alive or cannot be read still refuses.

    A scheduler observation that proves the foreign compute launcher's node
    holds no job for this user supplies a gone reading before this guard.
    Without that proof, a foreign run is freed by an exit receipt alone: no
    local pid probe answers for a pid issued elsewhere. The canonical
    ``exit.json`` beside a canonical worker record and a retired
    ``attempt-N-exit.json`` are read by the exit-record owner
    ``_run_exit_record``, under its strict reading: the receipt must name this
    run, so neither shape is freed by a file that merely stands where a receipt
    goes. Age never frees a launch.
    """
    from reckon.crew.recovery_liveness import (
        _record_is_known_foreign,
        _run_exit_record,
        _worker_record_liveness,
    )
    from reckon.crew.recovery_wait import _run_directory

    if reading.alive is True:
        return True
    foreign = _record_is_known_foreign(record)
    placed_unknown = reading.arm == LIVENESS_PLACED and reading.alive is None
    foreign_unknown = (
        foreign and reading.arm == LIVENESS_UNKNOWN and reading.alive is None
    )
    if placed_unknown or foreign_unknown:
        directory = _run_directory(record)
        retired = None
        if not (directory / WORKER_RECORD_NAME).exists():
            retired = _retired_attempt_ended(record)
        if retired is not None:
            return not retired
        if not _record_holds_a_worker(record):
            return False
        if foreign and _run_exit_record(record, require_run_id=True) is not None:
            return False
        return _worker_record_liveness(record) is not False
    return False


# ── A launch of an existing run id holds a reservation ──────────────────────
#
# Two doors can reach the same run between the moment one of them writes the
# attempt it is starting and the moment its supervisor writes the worker record.
# In that window every liveness read sees the older, ended attempt, and both
# doors prepare the same attempt. The reservation is the one coordination
# primitive that answers this: an exclusive create, keyed on the attempt the run
# is about to take, taken before a worktree is touched and freed by its own
# launch's end.
#
# The key is the newest attempt the run has a receipt for in its own directory,
# plus one — never the pointer (which the first door has already advanced),
# never the ledger (which records only promoted runs), and never the node's
# newest committed run (which is a different run for an older one). The
# in-flight ``attempt.json`` is deliberately not a receipt, so two racing doors
# compute the same key even after the first has written it.
RESERVATION_SUFFIX = ".reservation"
_RESERVATION_PATTERN = re.compile(r"^attempt-(\d+)\.reservation$")

# How many times a launch re-runs its reclaim-or-refuse decision before giving
# up, so a storm of reclaimers cannot spin.
_RESERVATION_ATTEMPTS = 8


@dataclasses.dataclass(frozen=True)
class LaunchReservation:
    """The attempt a launch holds, and the file that records the hold."""

    run_id: str
    attempt: int
    path: Path
    kind: str


def attempt_receipt_numbers(run_directory: Path) -> list[int]:
    """The attempt numbers the run directory holds a receipt for, ascending."""
    try:
        names = [path.name for path in run_directory.iterdir()]
    except OSError:
        return []
    return sorted(
        {
            int(match.group(1))
            for name in names
            if (match := _ATTEMPT_RECEIPT_PATTERN.match(name))
        }
    )


def run_holds_an_attempt_record(run_directory: Path) -> bool:
    """Whether this run id has launched before, so a launch is a relaunch."""
    if (run_directory / ATTEMPT_RECORD_NAME).exists():
        return True
    return bool(attempt_receipt_numbers(run_directory))


def _attempt_number(payload: Mapping[str, Any]) -> int | None:
    """The attempt a record names, taking a record that names none as the first.

    A canonical worker, exit or pointer record written before the attempt field
    existed belongs to the run's first attempt, which is how every other reader
    of those records takes one that names no attempt.
    """
    number = payload.get("attempt") or 1
    if isinstance(number, int) and not isinstance(number, bool):
        return number
    if isinstance(number, str) and number.isdigit():
        return int(number)
    return None


def _pointer_attempt_number(run_directory: Path) -> int | None:
    """The attempt the run's live pointer records, or None when it has none."""
    try:
        payload = read_pointer(run_directory.name)
    except CrewError:
        return None
    if not isinstance(payload, Mapping):
        return None
    return _attempt_number(payload)


def launch_reservation_key(run_directory: Path) -> int:
    """The attempt this launch takes, from what the run's storage records.

    The key is the greatest of the readings the run's own directory and pointer
    carry, never an input local to the door, so every door computes the same
    number from what is on disk.

    A receipt — an ``attempt-N`` receipt, or a canonical ``worker.json`` or
    ``exit.json`` — answers the newest attempt the run has taken, so the launch
    takes the next. A run can hold an attempt that was never retired into
    receipts: a launch that wrote its canonical record and ended before a later
    attempt archived it. Reading only the retired names would hand a relaunch
    the number that attempt already took, so the canonical records are read too.

    With no receipt on disk the run has taken no attempt that needs a fresh
    number, so the launch keeps the one it is already dispatched with. The
    marker is the attempt this launch or its door named, and the pointer is the
    attempt the run last published; taking the greater of the two keeps a
    compatibility launch, which carries no reservation of its own, on the
    attempt its pointer names rather than restarting at one. The in-flight
    ``attempt.json`` is never a receipt, so two doors racing on a first attempt
    still compute one key and the reservation they share refuses the second.
    """
    numbers = attempt_receipt_numbers(run_directory)
    for name in (WORKER_RECORD_NAME, EXIT_RECORD_NAME):
        payload = _read_reservation(run_directory / name)
        if payload is None:
            continue
        number = _attempt_number(payload)
        if number is not None:
            numbers.append(number)
    if numbers:
        return max(numbers) + 1
    readings: list[int] = []
    marker = _read_reservation(run_directory / ATTEMPT_RECORD_NAME)
    if marker is not None:
        number = _attempt_number(marker)
        if number is not None:
            readings.append(number)
    pointer = _pointer_attempt_number(run_directory)
    if pointer is not None:
        readings.append(pointer)
    return max(readings) if readings else 1


def launch_reservation_path(run_directory: Path, attempt: int) -> Path:
    return run_directory / f"attempt-{attempt}{RESERVATION_SUFFIX}"


def reservations_in(
    run_directory: Path,
) -> list[tuple[int, Path, Mapping[str, Any]]]:
    """Every reservation the run directory holds, ascending by attempt.

    The attempt is read from the file name by this module's own pattern and
    the payload by its own reader, so every caller that has to answer a
    question about an ``attempt-N.reservation`` file — the launch taking one,
    the parked reading deciding whether one outruns the worker record — gets
    the same answer about the same file. A reservation whose payload cannot
    be read as a mapping carries no attempt anyone can act on and is skipped.
    """
    try:
        names = [path.name for path in run_directory.iterdir()]
    except OSError:
        return []
    found: list[tuple[int, Path, Mapping[str, Any]]] = []
    for name in names:
        match = _RESERVATION_PATTERN.match(name)
        if match is None:
            continue
        path = run_directory / name
        payload = _read_reservation(path)
        if payload is None:
            continue
        found.append((int(match.group(1)), path, payload))
    found.sort(key=lambda item: item[0])
    return found


def latest_reservation(
    run_directory: Path,
) -> tuple[int, Path, Mapping[str, Any]] | None:
    """The highest-numbered reservation the run directory holds, with its attempt."""
    found = reservations_in(run_directory)
    return found[-1] if found else None


def _adoptable_floor(run_directory: Path, from_record: int) -> int:
    """The lowest attempt a launch may adopt as the reservation its door took.

    The pointer names the attempt the run last started, and one past it is the
    attempt a launch normally starts. An attempt that never left a receipt has
    not consumed that number, though: the door's own reservation key, read from
    the receipts, is that same attempt again, and the door reserved it. Adopting
    only from one past the pointer then skipped the door's reservation, the
    launch reserved the same attempt a second time, met its own live file, and
    refused itself. On 15 November a run whose wait-lift died before its worker
    started could not be resumed at all for that reason. The floor is therefore
    never above the receipt-derived key.
    """
    return min(from_record, launch_reservation_key(run_directory))


def _reservation_taken_by_this_process(
    run_directory: Path, *, at_least: int = 1
) -> LaunchReservation | None:
    """The live reservation this process owns, so a launch can adopt its own.

    A door that reserves an attempt and then launches through a seam that does
    not carry the reservation must still have the supervisor recorded on the
    reservation it took, or the hold names the door and is freed only when the
    door exits. Only an unrecorded reservation this very process took, for this
    launch's attempt or a later one, is adopted; another process's hold is never
    taken over, and neither is an earlier attempt's.
    """
    for attempt, path, payload in reservations_in(run_directory):
        if payload.get("supervisor_pid") is not None:
            continue
        if not _reservation_names_this_process(payload):
            continue
        if attempt < at_least:
            continue
        return LaunchReservation(
            run_id=str(payload.get("run_id") or run_directory.name),
            attempt=attempt,
            path=path,
            kind=str(payload.get("kind") or ""),
        )
    return None


def _read_reservation(path: Path) -> Mapping[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, Mapping) else None


def _reservation_launcher(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The process that took this reservation, as a liveness record.

    A reservation taken by this version records its door under ``launcher_pid``,
    because ``pid`` belongs to the process that runs the attempt — the
    supervisor the launch starts. A reservation written before that split names
    its door under ``pid``, and there the two are the same process, so the
    older field is the fallback rather than a second answer.
    """
    pid = payload.get("launcher_pid")
    if pid is None:
        return {
            "pid": payload.get("pid"),
            "pid_start_time": payload.get("pid_start_time"),
        }
    return {
        "pid": pid,
        "pid_start_time": payload.get("launcher_pid_start_time"),
    }


def _reservation_names_this_process(payload: Mapping[str, Any]) -> bool:
    """Whether the process reading this reservation is the one that took it."""
    return _reservation_launcher(payload).get("pid") == os.getpid()


def _reservation_age_seconds(path: Path) -> float | None:
    """How long ago the reservation was written, from the file's own mtime.

    The file's write time is what the release measures, not the ``at`` field it
    carries: the mtime is set by the filesystem when the reservation is taken
    and cannot be inherited from a template, so a reservation copied or rewritten
    is dated by when it landed rather than by a stamp someone else composed.
    """
    try:
        written = path.stat().st_mtime
    except OSError:
        return None
    return time.time() - written


def _attempt_leaves_a_worker_record(run_directory: Path, attempt: int) -> bool:
    """Whether an attempt left a record that a worker was started for it.

    The canonical ``worker.json`` is the supervisor's own account of the worker
    it spawned, and a retired attempt leaves the same payload as an
    ``attempt-N-worker.json`` receipt. Either one means the launch reached its
    supervisor, so the reservation must keep holding however old it is.
    """
    if _attempt_artifact_path(run_directory, WORKER_RECORD_NAME, attempt).exists():
        return True
    payload = _read_reservation(run_directory / WORKER_RECORD_NAME)
    if payload is None:
        return False
    return _attempt_number(payload) == attempt


def _unreached_launch(
    payload: Mapping[str, Any], run_directory: Path | None, attempt: int | None
) -> bool:
    """Whether this reservation's launch never reached a worker, and is stale.

    A launch that dies between taking its reservation and recording a
    supervisor leaves the reservation naming the process that reserved it. When
    that process is a long-lived door — the admit service, a station — the
    reservation reads as in flight for the door's whole life, nothing retries
    the run, and a relaunch is refused on a hold no worker stands behind.

    So a reservation is treated as unreached once it names no supervisor, its
    attempt left no worker record, and it is older than
    :data:`UNREACHED_LAUNCH_BOUND_SECONDS`. The bound keeps a launch slowed by
    storage from being reclaimed mid-flight; the fence in
    :func:`_refuse_superseded_launch` is what makes the release safe, because a
    launch that was released and relaunched abandons rather than starting a
    second supervisor.
    """
    if run_directory is None or attempt is None:
        return False
    if payload.get("supervisor_pid") is not None:
        return False
    if _attempt_leaves_a_worker_record(run_directory, attempt):
        return False
    age = _reservation_age_seconds(launch_reservation_path(run_directory, attempt))
    return age is not None and age >= UNREACHED_LAUNCH_BOUND_SECONDS


def reservation_in_flight(
    payload: Mapping[str, Any] | None,
    *,
    run_directory: Path | None = None,
    attempt: int | None = None,
) -> bool:
    """Whether a reservation still holds its attempt.

    Once a supervisor is recorded the reservation is freed by that supervisor's
    exit, whatever the reserving process is doing — the admit service outlives
    every run it launches. The one exception is a run parked on a declared
    wait: its worker has ended its turn, the supervisor beside it is idle, and
    the reservation holds nothing a resume could collide with, so the hold
    lifts while the park stands and returns the moment a worker is running.

    Before one is recorded, the reserving process itself is the launch, and
    while it lives the launch is in flight, including a launch still waiting for
    a scheduler slot.

    The attempt's own exit receipt answers for all of it: a reservation whose
    attempt recorded its end holds nothing, whatever process it names, because
    the launch that receipt describes is over.

    A live reserving process is not by itself enough to hold the attempt
    forever, though: an attempt that recorded no supervisor and left no worker
    record and is older than :data:`UNREACHED_LAUNCH_BOUND_SECONDS` never
    reached its worker, so age frees that shape too — a reservation naming a
    supervisor, or one whose attempt left a worker record, is otherwise held on
    its liveness alone.

    A pid that names this host's station names no process of this run, whichever
    field carries it: the station launches runs from inside its own long-lived
    process and outlives every one of them, so its liveness says nothing about
    whether a worker is coming. A reservation naming the station as its
    supervisor therefore holds nothing at all, and one whose door is the station
    is judged by its age like any other launch that reached no supervisor.
    """
    if not isinstance(payload, Mapping):
        return False
    # An attempt that recorded its own end holds nothing, whatever process the
    # reservation names. The hold scan asks this as well, but a launch also
    # asks about one attempt at a time — the reservation standing where it is
    # about to write its own, or an attempt a caller names on its own — and
    # those questions never reach that scan, so an ended attempt still refused
    # them.
    reserved = attempt if isinstance(attempt, int) else _attempt_number(payload)
    if (
        run_directory is not None
        and reserved is not None
        and _reserved_attempt_ended(run_directory, reserved)
    ):
        return False
    holder_running = _reservation_holder_running(payload)
    if payload.get("supervisor_pid") is not None:
        supervisor = {
            "pid": payload.get("supervisor_pid"),
            "pid_start_time": payload.get("supervisor_pid_start_time"),
        }
        if pid_belongs_to_the_station(supervisor["pid"]):
            # The station is not this run's process, whatever the record names.
            # A reservation written by a launch made inside the station's own
            # process has been seen naming the station as its supervisor, and
            # then the supervisor arm below holds the attempt for as long as the
            # station lives: age never frees a reservation that names a
            # supervisor, so nothing could declare that attempt ended. A pid
            # naming this host's station names no worker and holds nothing.
            return False
        if not holder_running(supervisor):
            return False
        # An idle supervisor holds nothing. A run whose worker has parked on a
        # declared wait has ended its turn, and the supervisor beside it is
        # waiting on a worker that is doing no work, so a reservation held on
        # that supervisor's liveness refuses a resume for as long as the park
        # stands. A worker that is still running is not parked, and its
        # reservation still holds.
        return not _run_is_parked_on_a_declared_wait(run_directory)
    launcher = _reservation_launcher(payload)
    if pid_belongs_to_the_station(launcher.get("pid")):
        # A reservation naming this host's station names the door that was
        # asked to launch, not anything of the run: the station outlives every
        # run it starts, so its liveness is no evidence that a worker is coming.
        # What remains as evidence is the launch's own age, which is the same
        # reading an attempt that never reached a worker is given.
        return not _unreached_launch(payload, run_directory, attempt)
    if not holder_running(launcher):
        return False
    return not _unreached_launch(payload, run_directory, attempt)


def _reservation_holder_running(
    payload: Mapping[str, Any],
) -> Callable[[Mapping[str, Any]], bool]:
    """The liveness test that applies to a reservation's named process.

    A process id means something only in the process table of the host that
    issued it. A reservation taken here is judged by probing its pid here,
    matched against the start time recorded beside it. A reservation taken on
    another host names a pid this host cannot read at all — the number may
    belong to an unrelated local process — so it is judged by that host's own
    scheduler allocation first: a compute host holding no job for this user
    cannot hold the launch. Otherwise its heartbeat supplies the existing
    host-level reading, without probing a foreign pid on this machine.

    A record naming no host is the shape an older launch wrote. It keeps the
    local reading it was always given, because nothing on disk says the pid
    belongs elsewhere.
    """
    host = payload.get("launcher_host")
    if isinstance(host, str) and host and host != _reservation_host():
        home = crew_home()

        def foreign(_record: Mapping[str, Any]) -> bool:
            from reckon.crew.recovery_liveness import launcher_host_is_gone

            if launcher_host_is_gone(payload):
                return False
            return host_heartbeat.host_is_live(home, host)

        return foreign

    def local(record: Mapping[str, Any]) -> bool:
        return record_process_alive(record, process_alive) is True

    return local


def _reservation_host() -> str:
    """The host a launch here records on its reservation."""
    return host_heartbeat.heartbeat_host()


def _run_is_parked_on_a_declared_wait(run_directory: Path | None) -> bool:
    """Whether the run this reservation holds has parked on a declared wait."""
    if run_directory is None:
        return False
    from reckon.crew.recovery_liveness import parked_on_declared_wait

    try:
        record = read_pointer(run_directory.name)
    except CrewError:
        return False
    return parked_on_declared_wait(record) is not None


def _reserved_attempt_ended(run_directory: Path, attempt: int) -> bool:
    """Whether the reserved attempt's own exit receipt is on disk.

    A reservation whose attempt recorded its end is freed by that record
    whatever process the reservation names. The admitting process outlives every
    run it launches, so a hold left naming it would keep the run unlaunchable
    for that process's whole life; the exit receipt is the launch's own end,
    written to shared storage, and it is the same fact a launch on another host
    is freed by.

    Read from the directory the caller holds, never from one resolved again out
    of this process's own crew home: the launcher hands a door the run
    directory it is working in, and a process whose crew home is elsewhere — the
    station's overlay home, a reader inspecting a peer's run afterwards — would
    otherwise report every receipt absent and refuse the launch the receipt was
    written for.

    Read under the strict rule the exit-record owner applies: a truncated
    receipt, or one naming no run, is not this attempt's account of its end and
    frees nothing.
    """
    try:
        payload = json.loads(
            (run_directory / f"attempt-{attempt}-exit.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return False
    if not isinstance(payload, Mapping):
        return False
    return str(payload.get("run_id") or "") == run_directory.name


def held_launch_reservation(
    run_directory: Path,
    *,
    exclude_attempt: int | None = None,
    before_attempt: int | None = None,
) -> Mapping[str, Any] | None:
    """The reservation still holding an attempt.

    ``exclude_attempt`` drops one attempt's reservation and ``before_attempt``
    drops every attempt older than that number: an older attempt's launch has
    already been superseded, so its reservation cannot guard a later one.

    A reservation whose attempt has ended is not a hold for any reader. The
    attempt's own exit receipt is what shows it ended, so a launch that failed
    to record its supervisor — leaving the reservation naming the door, which
    may outlive every run it launches — is freed when its worker exits rather
    than when the door does.
    """
    try:
        names = [path.name for path in run_directory.iterdir()]
    except OSError:
        return None
    for name in sorted(names):
        match = _RESERVATION_PATTERN.match(name)
        if match is None:
            continue
        attempt = int(match.group(1))
        if exclude_attempt is not None and attempt == exclude_attempt:
            continue
        if before_attempt is not None and attempt < before_attempt:
            continue
        if _reserved_attempt_ended(run_directory, attempt):
            continue
        payload = _read_reservation(run_directory / name)
        if reservation_in_flight(payload, run_directory=run_directory, attempt=attempt):
            return payload
    return None


def _reservation_refusal(run_id: str, payload: Mapping[str, Any]) -> CrewError:
    """The refusal a launch owes a run whose attempt is already in flight."""
    attempt = payload.get("attempt")
    supervisor = payload.get("supervisor_pid")
    holder = f" (supervisor pid {supervisor})" if supervisor is not None else ""
    return CrewError(
        f"run {run_id!r} already has attempt {attempt} in flight{holder}: a "
        "launch of this run has begun and has not ended, so a launch that "
        "started now would run a second worker beside it; observe or stop it "
        "before launching again"
    )


def _create_reservation(path: Path, payload: Mapping[str, Any]) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(dict(payload), handle)
    return True


def _set_reservation_aside(path: Path) -> None:
    """Retire an abandoned reservation without deleting a file a reader holds."""
    with contextlib.suppress(OSError):
        os.rename(path, path.with_name(f"{path.name}.reclaimed.{os.getpid()}"))


def reserve_launch_attempt(
    run_directory: Path, run_id: str, *, kind: str
) -> LaunchReservation:
    """Reserve the attempt this launch is about to start, or refuse.

    The key is computed from the run's own receipts on every pass, so a door
    that loses a reclaim reads the same number the winner took rather than a
    stale one of its own.

    The claim is read again here, before the reservation is written: an
    admission pass releases a launch span that overran its bound and records
    the release, and a launch merely slowed by storage reaches this point after
    that release. Writing the reservation then would put a second worker
    beside the redispatch the release earned, so the release refuses this
    launch before it takes anything.
    """
    from reckon.crew.dispatch_refusals import refuse_a_released_launch

    refuse_a_released_launch(run_id)
    held = held_launch_reservation(run_directory)
    if held is not None:
        raise _reservation_refusal(run_id, held)
    for _ in range(_RESERVATION_ATTEMPTS):
        attempt = launch_reservation_key(run_directory)
        path = launch_reservation_path(run_directory, attempt)
        launcher_pid = os.getpid()
        payload = {
            "run_id": run_id,
            "attempt": attempt,
            "kind": kind,
            # The reservation names the process that will run the attempt, never
            # the one that asked for it. A launch made inside a long-lived door —
            # the station, an admit service — would otherwise name a process that
            # outlives every run it launches: the hold would read as in flight
            # for the door's whole life, and nothing could declare the attempt
            # ended. ``pid`` is left for the supervisor the launch starts, and
            # the door that took the reservation is recorded beside it under
            # names of its own, for the fences that must recognise the process
            # which took this attempt.
            "pid": None,
            "pid_start_time": None,
            "launcher_pid": launcher_pid,
            "launcher_pid_start_time": _process_start_time(launcher_pid),
            "launcher_host": _reservation_host(),
            "at": _utc_now(),
            "supervisor_pid": None,
            "supervisor_pid_start_time": None,
        }
        if _create_reservation(path, payload):
            _publish_reservation_host()
            return LaunchReservation(
                run_id=run_id, attempt=attempt, path=path, kind=kind
            )
        existing = _read_reservation(path)
        if reservation_in_flight(
            existing, run_directory=run_directory, attempt=attempt
        ):
            raise _reservation_refusal(run_id, existing or payload)
        _set_reservation_aside(path)
    raise CrewError(
        f"run {run_id!r} could not reserve an attempt: another launch kept taking it"
    )


def record_reservation_supervisor(reservation: LaunchReservation, pid: int) -> bool:
    """Record the supervisor on the reservation before it is waited for.

    Recorded at spawn rather than after the survival wait, so no interval holds
    a live supervisor that the reservation does not name.

    The answer is whether the rewrite landed. A rewrite that cannot be written
    leaves the hold naming the reserving process, which on a long-lived admit
    service would outlast every run it launches; the caller reports that rather
    than suppressing it, and the attempt's own exit receipt still frees the
    hold in its own time.
    """
    payload = _read_reservation(reservation.path)
    if not isinstance(payload, Mapping):
        payload = {
            "run_id": reservation.run_id,
            "attempt": reservation.attempt,
            "kind": reservation.kind,
            "at": _utc_now(),
        }
    record = dict(payload)
    # ``pid`` names the process of this attempt, and the supervisor is it: a
    # reader asking whether the attempt is still running asks about the
    # supervisor's process, and the process that took the reservation is only
    # the door. Keeping ``pid`` on the door is what made a station-launched
    # reservation read as in flight for the station's whole life.
    record["pid"] = pid
    record["pid_start_time"] = _process_start_time(pid)
    record["supervisor_pid"] = pid
    record["supervisor_pid_start_time"] = _process_start_time(pid)
    try:
        _write_json(reservation.path, record)
    except OSError:
        return False
    return True


SUPERVISOR_UNRECORDED_WARNING = (
    "the launch reservation could not be rewritten to name its supervisor"
)


def record_supervisor(reservation: LaunchReservation, pid: int) -> None:
    """Record the supervisor on the reservation, warning when the write fails.

    A rewrite that does not land leaves the hold naming the process that
    reserved it rather than the supervisor, so the failure is reported where a
    caller reads it — this process's stderr — and never stored on the run's
    pointer: a pointer field outlives the failure it describes, because no
    later launch clears it. The launch itself has already succeeded; the
    reserved attempt's own exit receipt is what frees the hold in its own time.
    """
    if record_reservation_supervisor(reservation, pid):
        return
    print(
        f"reckon: run {reservation.run_id!r} attempt {reservation.attempt}: "
        f"{SUPERVISOR_UNRECORDED_WARNING}; pid {pid} is not named on it, and the "
        "attempt's exit receipt frees it",
        file=sys.stderr,
    )


def refuse_held_launch(run_id: str, run_directory: Path) -> None:
    """Refuse a door that takes no reservation while another launch holds one.

    An in-harness launch is delegated rather than spawned and starts no
    supervisor, so nothing on disk records the end of the session it attaches
    to; it takes no reservation of its own, and it must not start beside a CLI
    launch that holds one.
    """
    held = held_launch_reservation(run_directory)
    if held is not None:
        raise _reservation_refusal(run_id, held)


def release_launch_reservation(
    reservation: LaunchReservation | None, *, only_when_unspawned: bool = False
) -> None:
    """Drop a reservation this launch took but never turned into a worker."""
    if reservation is None:
        return
    if only_when_unspawned:
        payload = _read_reservation(reservation.path)
        if isinstance(payload, Mapping) and payload.get("supervisor_pid") is not None:
            return
    with contextlib.suppress(OSError):
        reservation.path.unlink(missing_ok=True)


def release_a_withdrawn_reservation(
    run_directory: Path, payload: Mapping[str, Any], *, reason: str
) -> bool:
    """Release one reservation whose door has declared it will not launch it.

    Only a reservation that never became a launch may be released this way:
    one naming a supervisor belongs to a worker's launch, and one whose attempt
    left a worker record or an exit receipt already accounts for itself. The
    caller decides whether the door has declared itself withdrawn; this checks
    only that nothing was launched and take it at its word.

    The attempt's own exit receipt is written before the reservation is let go,
    so a reader that arrives between the two unlinks sees the attempt ended
    rather than an attempt that never happened.
    """
    attempt = payload.get("attempt")
    if not isinstance(attempt, int):
        return False
    if payload.get("supervisor_pid") is not None:
        return False
    if _attempt_leaves_a_worker_record(run_directory, attempt):
        return False
    if _reserved_attempt_ended(run_directory, attempt):
        return False
    _write_attempt_artifact(
        run_directory,
        EXIT_RECORD_NAME,
        {
            "run_id": str(payload.get("run_id") or run_directory.name),
            "exit_code": None,
            "detail": reason,
            "cause": "the launch was withdrawn before it recorded a supervisor",
            "recorded_at": _utc_now(),
        },
        attempt=attempt,
    )
    with contextlib.suppress(OSError):
        launch_reservation_path(run_directory, attempt).unlink()
    return True


def _publish_reservation_host() -> None:
    """Refresh this host's beat, so an off-host reader can judge its holders.

    Best effort: a beat that cannot be written must not refuse a launch. The
    cost of a miss is a reservation whose holder reads as unknown from
    elsewhere, which is the reading this host's reservations had before the
    beat existed.
    """
    with contextlib.suppress(OSError):
        host_heartbeat.publish_host_heartbeat(crew_home())


def release_unspawned_reservations(run_directory: Path, *, reason: str) -> int:
    """Drop reservations this process took and never turned into a worker.

    A door that takes a reservation and then declines to launch leaves the hold
    standing. A launch whose worker ends is freed by the attempt's exit receipt,
    and a launch that fails before its supervisor is recorded files one; a door
    that never launched has neither, so the reservation holds until
    :data:`UNREACHED_LAUNCH_BOUND_SECONDS` passes. A door that knows it is not
    launching is the one party able to say so at once, and it took these
    reservations itself.

    Only reservations naming this process with no supervisor recorded are
    dropped. One naming a supervisor belongs to a launch already under way,
    which is not this door's to end.

    The answer is how many were dropped.
    """
    dropped = 0
    try:
        names = [path.name for path in run_directory.iterdir()]
    except OSError:
        return dropped
    for name in sorted(names):
        if _RESERVATION_PATTERN.match(name) is None:
            continue
        path = run_directory / name
        payload = _read_reservation(path)
        if not isinstance(payload, Mapping):
            continue
        if not _reservation_names_this_process(payload):
            continue
        if payload.get("launcher_host") not in (None, _reservation_host()):
            continue
        if release_a_withdrawn_reservation(run_directory, payload, reason=reason):
            dropped += 1
    return dropped


def _record_unreached_launch(
    run_directory: Path,
    reservation: LaunchReservation | None,
    failure: BaseException,
) -> None:
    """File the attempt's exit receipt for a launch that never reached a worker.

    A launch that ends between taking its reservation and recording a
    supervisor leaves nothing on disk saying it ended, so its reservation keeps
    holding the run for as long as the process that reserved it lives. The
    attempt's own exit receipt is the account that frees it, written here on
    every such path and naming the cause.

    Nothing is written once a supervisor is recorded: from then on the
    supervisor's exit is the attempt's end, and a receipt written beside a
    running worker would free a hold that still has one behind it.
    """
    if reservation is None:
        return
    payload = _read_reservation(reservation.path)
    if isinstance(payload, Mapping) and payload.get("supervisor_pid") is not None:
        return
    cause = f"{type(failure).__name__}: {failure}"
    _write_attempt_artifact(
        run_directory,
        EXIT_RECORD_NAME,
        {
            "run_id": reservation.run_id,
            "exit_code": None,
            "detail": "the launch ended before it recorded a supervisor",
            "cause": cause,
            "recorded_at": _utc_now(),
        },
        attempt=reservation.attempt,
    )


def _refuse_superseded_launch(
    run_directory: Path, reservation: LaunchReservation | None, run_id: str
) -> None:
    """Abandon a launch whose attempt another launch has already taken.

    A reservation released as unreached is free for a relaunch, and that
    relaunch takes the next attempt for the run. The original launch may still
    be alive — stalled on storage, not dead — so immediately before it starts
    its supervisor it re-reads the reservation it took. A reservation that has
    gone (removed, or set aside as reclaimed), or a newer attempt reserved for
    the run, means another launch owns the run now; starting a second supervisor
    would put two workers in one worktree.
    """
    if reservation is None:
        return
    payload = _read_reservation(reservation.path)
    if payload is None:
        raise CrewError(
            f"run {run_id!r} attempt {reservation.attempt}: this launch's "
            "reservation is no longer on disk, so another launch has taken the "
            "run; it abandons without starting a supervisor"
        )
    if not _reservation_names_this_process(payload):
        raise CrewError(
            f"run {run_id!r} attempt {reservation.attempt}: the reservation now "
            f"names pid {_reservation_launcher(payload).get('pid')} rather than "
            "this launch, so another launch has taken the run; it abandons "
            "without starting a supervisor"
        )
    for name in sorted(p.name for p in run_directory.iterdir()):
        match = _RESERVATION_PATTERN.match(name)
        if match is not None and int(match.group(1)) > reservation.attempt:
            raise CrewError(
                f"run {run_id!r} attempt {reservation.attempt}: attempt "
                f"{match.group(1)} has been reserved since this launch took its "
                "own, so this launch abandons without starting a supervisor"
            )


def _prepare_attempt_records(
    run_directory: Path,
    *,
    run_id: str,
    attempt: int,
    attempt_kind: str,
    attempt_started_at: str,
) -> None:
    """Publish current attempt identity and retire prior canonical records.

    The immutable attempt files retain every worker and exit receipt. The two
    canonical names remain the classifier's current-attempt surface, so they
    are cleared before a new supervisor can start, and the marker goes down
    first so a late exit from the previous supervisor cannot reclaim them while
    the replacement is launching.

    A live attempt's records are never retired. The canonical names are what
    the classifier reads for the attempt running now, so replacing them with a
    newer attempt's would report a working run as halted; the worker record
    would be unlinked outright, taking the only account of the running worker.
    A launch that finds a live holder is refused here, before the marker or any
    record is written, so a second launch that ends without holding the session
    leaves the incumbent's pointer phase, pids and records exactly as it found
    them.

    The holder is resolved by :func:`live_worker_reading`, the same read the
    resumption refusal takes its pid from, rather than through a private copy:
    that read asks both the pointer's pid and the worker record the supervisor
    writes beside the stream, reaches a worker reparented away from both through
    the environment mark, and refuses to name a pid at all for a run this host
    did not launch. A second copy of that composition answered None for exactly
    the reparented worker it was written to protect. The refusal names the
    holder by the arm that found it, so a worker reached by its session is
    named by its session rather than by a recorded pid the table no longer
    holds.

    A canonical record is removed only once its content is filed, because it is
    the only copy the run's readers answer the run's end from. The account a
    canonical record carries can be the newer one: a stop that observed the
    same attempt's end writes the canonical record afresh while the attempt's
    own receipt keeps the supervisor's earlier sighting. Filing that under the
    attempt's own name would overwrite the elder account, and filing it at a
    free attempt number would name a second attempt that never happened, so it
    takes a name beside the attempt's receipt instead.
    """
    from reckon.crew.recovery_liveness import live_worker_reading

    try:
        record = read_pointer(run_id)
    except CrewError:
        record = {}
    holder = live_worker_reading(record)
    if _launch_refused_by(record, holder):
        raise CrewError(
            _live_worker_refusal(
                run_id,
                holder,
                "a launch that started now would retire its worker record, so "
                "the run would read as halted while its worker kept working; "
                "observe or stop it before launching again",
                record,
            )
        )
    _record_launcher_job(run_id, record)
    _supervisor_write(
        run_directory / ATTEMPT_RECORD_NAME,
        {
            "run_id": run_id,
            "attempt": attempt,
            "attempt_kind": attempt_kind,
            "attempt_started_at": attempt_started_at,
        },
    )
    for name in (WORKER_RECORD_NAME, EXIT_RECORD_NAME):
        current = run_directory / name
        try:
            payload = json.loads(current.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        if isinstance(payload, Mapping):
            archived = dict(payload)
            try:
                recorded_attempt = int(archived.get("attempt") or attempt - 1)
            except (TypeError, ValueError):
                recorded_attempt = max(1, attempt - 1)
            archived["attempt"] = recorded_attempt
            # An immutable receipt already at this number is that attempt's own
            # account of itself, written when it ended. The canonical record
            # being retired here is a copy of it, so overwriting would replace
            # the elder account with a younger copy of the same content and, if
            # the numbers arrive out of order, with a different attempt's.
            if _file_retired_record(
                run_directory, name, archived, attempt=recorded_attempt
            ):
                current.unlink(missing_ok=True)
            # Otherwise nothing was filed, so this record is the only copy of
            # what it holds and removing it would destroy that account.
        else:
            current.unlink(missing_ok=True)


def _file_retired_record(
    run_directory: Path,
    name: str,
    record: Mapping[str, Any],
    *,
    attempt: int,
) -> bool:
    """File a canonical record so its content survives before it is removed.

    Returns whether the content now lives in the run directory under an
    attempt's own name. An attempt's receipt is never overwritten, and a second
    account of one attempt is never filed as another attempt: it takes its own
    name beside the receipt, which no reader of the attempt's receipt picks up.
    """
    archived_path = _attempt_artifact_path(run_directory, name, attempt)
    if not archived_path.exists():
        return _supervisor_write(archived_path, record)
    if _filed_record_holds(archived_path, record):
        return True
    stem = Path(name).stem
    number = 0
    while True:
        number += 1
        suffix = "" if number == 1 else f"-{number}"
        retired_path = run_directory / f"attempt-{attempt}-{stem}-retired{suffix}.json"
        if not retired_path.exists():
            return _supervisor_write(retired_path, record)
        if _filed_record_holds(retired_path, record):
            return True


def _filed_record_holds(path: Path, record: Mapping[str, Any]) -> bool:
    """Whether the file already carries exactly this record."""
    try:
        filed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(filed, Mapping) and dict(filed) == dict(record)


def _attempt_is_current(run_directory: Path, attempt: int) -> bool:
    """Whether the run directory still names this supervisor's attempt."""
    try:
        marker = json.loads(
            (run_directory / ATTEMPT_RECORD_NAME).read_text(encoding="utf-8")
        )
        return isinstance(marker, Mapping) and int(marker.get("attempt")) == attempt
    except (OSError, TypeError, ValueError):
        return False


def _write_attempt_artifact(
    run_directory: Path,
    name: str,
    payload: Mapping[str, Any],
    *,
    attempt: int,
) -> bool:
    """Write an immutable receipt and expose it only while its attempt is current."""
    if name == WORKER_RECORD_NAME:
        try:
            current = json.loads((run_directory / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            current = None
        if (
            isinstance(current, Mapping)
            and isinstance(current.get("attempt"), int)
            and current["attempt"] >= attempt
            and current.get("run_id") == payload.get("run_id")
            and current.get("pid") is not None
            and current.get("pid") == payload.get("pid")
            and current.get("pid_start_time") == payload.get("pid_start_time")
            and _attempt_is_current(run_directory, attempt)
            and _attempt_artifact_path(run_directory, name, current["attempt"]).exists()
        ):
            # The spawn callback already filed this worker. The supervisor's
            # later confirmation must not turn the same process into a new
            # attempt merely because its immutable receipt exists.
            return True
    number = _free_attempt_number(run_directory, name, attempt)
    record = {**payload, "attempt": number}
    written = _supervisor_write(
        _attempt_artifact_path(run_directory, name, number), record
    )
    if _attempt_is_current(run_directory, attempt):
        written = _supervisor_write(run_directory / name, record) and written
    return written


# The environment variables the supervisor must inherit to find the run it was
# asked to hold. A per-run supervisor resolves the run through reckon's crew
# home, so one started with the fleet batch step's own environment reads the
# node's default home, finds no run, and exits at once -- while the dispatch
# that asked for it records a live pid and returns success. Carrying these
# values in the spec is what lets the batch step start the supervisor under the
# dispatcher's configuration rather than its own.
#
#   RECKON_HOME           the crew home: live pointers, manifests, worktrees
#   RECKON_STATE_ROOT     the state root the crew home resolves under
#   RECKON_MOUNTS_PATH    the mounts.json naming each project's docs tree
#   RECKON_FLIGHT_CONFIG  the routing and lane configuration
#   RECKON_RUN_STORE      the durable run store's database path
CREW_STATE_ENVIRONMENT = (
    "RECKON_HOME",
    "RECKON_STATE_ROOT",
    "RECKON_MOUNTS_PATH",
    "RECKON_FLIGHT_CONFIG",
    "RECKON_RUN_STORE",
)

# How long dispatch waits, after the supervisor has been started, to confirm it
# is still running before reporting the run directory's pid as a live worker. A
# supervisor that cannot find its run exits within milliseconds of starting, so
# a short window tells a supervisor that reached its run from one that did not
# without holding a healthy dispatch open.
SUPERVISOR_SURVIVAL_SECONDS = 2.0
SUPERVISOR_SURVIVAL_POLL_SECONDS = 0.05


def _carried_crew_environment() -> dict[str, str]:
    """The dispatcher's values of every variable that relocates crew state.

    Only variables that are set are carried: an unset one must arrive at the
    supervisor as absent rather than as an empty string, which resolves
    differently from absent in every reader that falls back on a default.
    """
    return {
        name: os.environ[name]
        for name in CREW_STATE_ENVIRONMENT
        if os.environ.get(name)
    }


def _supervisor_exit_detail(run_directory: Path) -> str | None:
    """The detail from the supervisor's exit record, or None while none exists.

    Each attempt clears the canonical exit record before its supervisor starts,
    so the one read here belongs to the supervisor this dispatch just started
    rather than to a predecessor's.
    """
    try:
        record = json.loads(
            (run_directory / EXIT_RECORD_NAME).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    if not isinstance(record, Mapping):
        return None
    detail = str(record.get("detail") or "").strip()
    return detail or "the supervisor exited without recording a detail"


def _supervisor_launched_worker(run_directory: Path) -> bool:
    """Whether the supervisor's exit record names a worker it spawned.

    A supervisor that reached its run spawns the worker and writes the exit
    record with the worker's pid; a launch failure or a pre-spawn stop writes
    the same record with no worker pid and a detail. So a record naming a worker
    is the receipt of a launch that happened, whatever the worker then did. Each
    attempt clears the canonical record before its supervisor starts, so the one
    read here belongs to the supervisor this dispatch just started.
    """
    try:
        record = json.loads(
            (run_directory / EXIT_RECORD_NAME).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return False
    if not isinstance(record, Mapping):
        return False
    return record.get("worker_pid") is not None


def _confirm_supervisor_survived(pid: int, run_directory: Path, run_id: str) -> str:
    """Confirm the supervisor reached its run, and name the run on success.

    A dispatch that launched a worker must never be refused, so a supervisor
    whose exit record names the worker it spawned counts as having reached its
    run: the launch happened and its outcome belongs to the worker, not to the
    dispatch. That is the case a fast launch produces — the supervisor scans,
    spawns, collects and records inside this window — and it must return, not
    refuse.

    The refusal is reserved for a supervisor that exits inside the window
    without such a record: one that could not find its run, because it started
    under the wrong crew home, or one whose spawn failed. The batch step
    acknowledges a spawn as soon as the child exists, so a dispatch that
    returned such a pid would report a live worker that never started. The
    supervisor writes its exit record before it ends and ``process_alive`` reads
    a zombie as dead, so a short bounded wait tells a supervisor that reached
    its run from one that did not.
    """
    deadline = time.monotonic() + SUPERVISOR_SURVIVAL_SECONDS
    while True:
        if _supervisor_launched_worker(run_directory):
            return run_id
        detail = _supervisor_exit_detail(run_directory)
        if detail is not None:
            raise CrewError(
                f"the supervisor for {run_id} exited within "
                f"{SUPERVISOR_SURVIVAL_SECONDS:g}s of starting: {detail}"
            )
        if process_alive(pid) is False:
            raise CrewError(
                f"the supervisor for {run_id} exited within "
                f"{SUPERVISOR_SURVIVAL_SECONDS:g}s of starting without writing "
                "an exit record"
            )
        if time.monotonic() >= deadline:
            return run_id
        time.sleep(SUPERVISOR_SURVIVAL_POLL_SECONDS)


def _supervisor_spec(
    *,
    run_id: str,
    run_directory: Path,
    repo_root: Path,
    worktree: Path,
    plan: _backends.LaunchPlan,
    fenced: bool = False,
    prompt_path: Path,
    log_path: Path,
    stderr_path: Path,
    facts: Any | None = None,
    attempt: int = 1,
    attempt_kind: str = "dispatch",
    attempt_started_at: str = "",
) -> dict[str, Any]:
    """Describe everything the supervisor needs to take over the launch.

    The plan is written out in full — argv, working directory and environment —
    because the supervisor is a fresh process that never sees the resolved
    launch plan otherwise. Everything else names a path the supervisor writes
    to or reads from.
    """
    return {
        "run_id": run_id,
        "run_directory": str(run_directory),
        "repo": str(repo_root),
        # The variables that relocate crew state, carried so the batch step
        # starts this supervisor under the dispatcher's home rather than its own.
        "environment": _carried_crew_environment(),
        "worktree": str(worktree),
        # Whether this launch was composed inside the fence, carried so the
        # supervisor's boundary baseline reads the same two trees the dispatch
        # record names.
        "fenced": fenced,
        "prompt_path": str(prompt_path),
        "log_path": str(log_path),
        "stderr_path": str(stderr_path),
        "attempt": attempt,
        "attempt_kind": attempt_kind,
        "attempt_started_at": attempt_started_at or _utc_now(),
        # The argv the fleet's batch step runs verbatim when it is asked to
        # spawn this run, carried in the spec so the batch step stays free of
        # any knowledge of reckon's module layout.
        "argv": _supervisor_argv(spec_path=run_directory / SUPERVISOR_SPEC_NAME),
        "plan": {
            "argv": list(plan.argv),
            "cwd": plan.cwd,
            "environment": _persisted_worker_environment(
                plan.environment,
                facts=facts,
                fenced=fenced,
                backend_name=plan.backend,
                search_directories=plan.backend_search_path or None,
            ),
            "dialect": plan.dialect,
            "backend": plan.backend,
        },
    }


def _supervisor_argv(*, spec_path: Path) -> list[str]:
    """The argv that starts the per-run supervisor for one spec path.

    Kept in one place because the same vector is both forked here and written
    into the spec for the fleet's batch step to run verbatim, and the two must
    agree or a fleet spawn would start something other than what this process
    would have forked.

    The entry module is ``reckon.crew.supervisor_main`` and not dispatch itself:
    the crew package imports dispatch when it loads, so running dispatch as the
    main module re-executes an already-imported module and opens the
    supervisor's stderr with runpy's duplicate-import warning. Nothing imports
    the entry module, so the launch is quiet.
    """
    return [
        sys.executable,
        "-m",
        "reckon.crew.supervisor_main",
        SUPERVISOR_ENTRY,
        "--spec",
        str(spec_path),
    ]


# ── Launching through the fleet's batch step ────────────────────────────────
#
# On the SLURM fleet node every session runs as a step of one allocation, and a
# ``setsid``-detached child is reaped when its step ends — so a supervisor
# forked by a session dies with the session and takes its worker with it. The
# only process tree that outlives every step is the allocation's batch step,
# which reads one request per line from a FIFO in the runtime directory the
# fleet record publishes. When this process runs inside that allocation, the
# spawn is therefore delegated to the batch step through the FIFO rather than
# forked here, and the pid the batch step acknowledges is recorded on the run
# exactly as a forked supervisor's pid would be.
FLEET_RECORD_PATH_ENV = "RECKON_FLEET_RECORD"
FLEET_SPAWN_ENV = "RECKON_FLEET_SPAWN"
FLEET_FIFO_NAME = REQUEST_FIFO_NAME
FLEET_SPAWN_ACK_NAME = "spawned.json"
FLEET_SPAWN_ACK_BOUND_SECONDS = 10.0
FLEET_REQUEST_POLL_SECONDS = 0.02


def _read_fleet_record() -> dict[str, Any] | None:
    """The published fleet record, or None when none is readable.

    The fleet's supervisor owns where that record lives, so its path is asked
    of ``fleet_supervisor.state_directory`` rather than rebuilt here: a second
    resolver drifts from the owner and then reads a path that holds no record,
    which a spawn decision must not mistake for an absent fleet.
    """
    override = os.environ.get(FLEET_RECORD_PATH_ENV, "").strip()
    path = Path(override) if override else state_directory() / RECORD_NAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, Mapping) else None


def _fleet_spawn_enabled() -> bool:
    """Whether a launch may be delegated to the fleet's batch step.

    The lane is opt-in rather than inferred from the record alone. The batch
    step's ``spawn`` verb and this half land separately, and this workstation's
    fleet node publishes a record for every session running on it — so keying
    on the record would route every dispatch on the node into a FIFO whose
    reader may not yet know the verb, turning an ordinary dispatch into a
    ten-second refusal. The allocation that carries the verb enables the lane;
    everywhere else, and in every test that does not opt in, launches fork as
    they always have.
    """
    return os.environ.get(FLEET_SPAWN_ENV, "").strip().lower() in {
        "on",
        "1",
        "true",
        "yes",
    }


def _runs_inside_fleet_allocation(record: Mapping[str, Any]) -> bool:
    """Whether this process runs inside the allocation the record names.

    Two local proofs, either sufficient: the runtime directory the record
    publishes is the one this process was given, which only the allocation
    itself sets, or the job id matches this process's SLURM job. Anything else
    — no record, a stale record, a session on the login node — is a dispatch
    that forks as it always has.
    """
    runtime = str(record.get("runtime_dir") or "").strip()
    if runtime and os.environ.get("XDG_RUNTIME_DIR", "").strip() == runtime:
        return True
    job_id = str(record.get("job_id") or "").strip()
    return bool(job_id) and os.environ.get("SLURM_JOB_ID", "").strip() == job_id


def _fleet_runtime_dir(record: Mapping[str, Any]) -> Path | None:
    runtime = str(record.get("runtime_dir") or "").strip()
    return Path(runtime) if runtime else None


def _watch_request_slug(project: str) -> str:
    """A request id for a project's producer, free of the line's separator.

    The spawn request is one line of space-separated fields, so a project name
    that carries a space would otherwise split the id and shift the spec path
    into the wrong field.
    """
    return re.sub(r"\s+", "-", project.strip()) or "project"


def _write_fleet_request(fifo: Path, line: bytes, deadline: float) -> None:
    """Write one request line to the batch step's FIFO within the deadline.

    No reader within the deadline is a refusal, not a wait; the non-blocking
    open with its retry lives in :func:`_open_request_fifo`.
    """
    descriptor = _open_request_fifo(fifo, deadline)
    try:
        os.write(descriptor, line)
    except OSError as exc:
        raise CrewError(
            f"the fleet's request FIFO {fifo} refused the request: {exc}"
        ) from exc
    finally:
        os.close(descriptor)


def _read_spawn_ack(ack_path: Path) -> int | None:
    """The pid the batch step acknowledged, or None while none is written."""
    try:
        payload = json.loads(ack_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, Mapping):
        return None
    try:
        pid = int(payload.get("pid"))
    except (TypeError, ValueError):
        return None
    return pid if pid > 1 else None


def _spawn_through_fleet(
    runtime_dir: Path, request_id: str, spec_path: Path, ack_path: Path
) -> int:
    """Ask the batch step to start one spec and return the acknowledged pid.

    One line of three space-separated fields — the word ``spawn``, the run id
    and the spec path — is written to the runtime directory's FIFO, and the
    batch step answers by writing the started pid to the run directory. A
    stale acknowledgement is removed first so a previous attempt's file can
    never stand in for this one's.
    """
    deadline = time.monotonic() + FLEET_SPAWN_ACK_BOUND_SECONDS
    ack_path.unlink(missing_ok=True)
    line = f"spawn {request_id} {spec_path}\n".encode()
    _write_fleet_request(runtime_dir / FLEET_FIFO_NAME, line, deadline)
    while time.monotonic() < deadline:
        pid = _read_spawn_ack(ack_path)
        if pid is not None:
            return pid
        time.sleep(FLEET_REQUEST_POLL_SECONDS)
    raise CrewError(
        f"the fleet's batch step did not acknowledge the spawn of {request_id} "
        f"within {FLEET_SPAWN_ACK_BOUND_SECONDS:g}s"
    )


def supervised_launch(
    plan: _backends.LaunchPlan,
    *,
    run_directory: Path,
    repo_root: Path,
    worktree: Path,
    log_path: Path,
    stderr_path: Path,
    prompt_path: Path,
    attempt: int | None = None,
    reservation: LaunchReservation | None = None,
) -> int:
    """Start a run's supervisor for an already-built plan and return its pid.

    A resumption and a review dispatch reach the supervisor through here rather
    than through an in-process ``_spawn`` call: a worker started inline is a
    child of whoever is sweeping, so on the fleet it dies with that step, and
    off it the run's exit is never recorded because nothing waits on it. The
    spec is written before the supervisor is asked for, in the same order the
    dispatch path writes it, so a fleet spawn always finds its stderr path on
    disk.
    """
    _require_fleet_gate_open()
    from reckon.crew.promotion import discard_recorded

    if discard_recorded(run_directory.name):
        # A discard that landed while this launch composed removed the pointer
        # and recorded the departure, so the run is not the operator's any more.
        # This is the last step every resume and review launch takes before a
        # worker exists, and the worker's own first act is to publish a pointer,
        # which would undo the discard: the launch refuses here instead.
        raise CrewError(
            f"run {run_directory.name!r} was discarded while its launch composed; "
            "the launch is refused"
        )
    record = read_pointer(run_directory.name)
    stream_name = Path(log_path).name
    attempt_kind = "lane-change" if stream_name.startswith("lane-change-") else "resume"
    attempt_started_at = _utc_now()
    from_record = int(record.get("attempt") or 1) + 1
    if reservation is None:
        # A door that reserved the attempt and then launched through a seam that
        # does not carry the reservation leaves it on disk unclaimed. That
        # reservation was taken by this process for a launch at or after the
        # attempt this run's record names, so it is adopted here and the
        # supervisor is recorded on it: the hold then follows the worker rather
        # than the door that took it.
        reservation = _reservation_taken_by_this_process(
            run_directory, at_least=_adoptable_floor(run_directory, from_record)
        )
    if reservation is None:
        # Every launch that spawns a supervisor reserves the attempt it starts,
        # held until that attempt's own end. A door that reached here carried no
        # reservation: the run's marker, a receipt or its pointer names the
        # attempt, so the key is an on-disk reading and two doors racing on the
        # same run still compute one number between them.
        reservation = reserve_launch_attempt(
            run_directory, run_directory.name, kind=attempt_kind
        )
    if attempt is None:
        # A door launches exactly the attempt it reserved. The key reads the
        # pointer too, so a launch that reserved its own attempt is already on
        # the attempt the run's records name, and a launch that was handed a
        # reservation carries that reservation's attempt.
        attempt = reservation.attempt if reservation is not None else from_record
    try:
        _prepare_attempt_records(
            run_directory,
            run_id=run_directory.name,
            attempt=attempt,
            attempt_kind=attempt_kind,
            attempt_started_at=attempt_started_at,
        )
    except BaseException as failure:
        _record_unreached_launch(run_directory, reservation, failure)
        release_launch_reservation(reservation, only_when_unspawned=True)
        raise
    spec_path = run_directory / SUPERVISOR_SPEC_NAME
    try:
        _write_json(
            spec_path,
            _supervisor_spec(
                run_id=run_directory.name,
                run_directory=run_directory,
                repo_root=repo_root,
                worktree=worktree,
                plan=plan,
                fenced=bool(record.get("fenced")),
                prompt_path=prompt_path,
                log_path=log_path,
                stderr_path=stderr_path,
                attempt=attempt,
                attempt_kind=attempt_kind,
                attempt_started_at=attempt_started_at,
            ),
        )
        _refuse_superseded_launch(run_directory, reservation, run_directory.name)
        pid = _start_supervisor(spec_path, run_directory, run_directory.name)
    except BaseException as failure:
        _record_unreached_launch(run_directory, reservation, failure)
        raise
    if reservation is not None:
        record_supervisor(reservation, pid)
    return pid


def _start_supervisor(
    spec_path: Path,
    run_directory: Path,
    run_id: str,
    *,
    reservation: LaunchReservation | None = None,
) -> int:
    """Start the per-run supervisor and return the pid that runs it.

    Off the fleet this starts the supervisor through a short-lived intermediate
    that puts it in a session of its own and exits at once, so the supervisor's
    parent is never the launching process and it outlives that launcher. Its pid
    is a process group ``crew stop`` can signal, since the worker is spawned
    inside that group. On the fleet node a spawned supervisor would be reaped
    with the session step that made it, so the same argv is handed to the
    allocation's batch step instead and the caller waits, bounded, for the pid
    the step acknowledges.
    """
    _require_fleet_gate_open()
    fleet = _read_fleet_record()
    if (
        _fleet_spawn_enabled()
        and fleet is not None
        and _runs_inside_fleet_allocation(fleet)
    ):
        runtime_dir = _fleet_runtime_dir(fleet)
        if runtime_dir is not None:
            try:
                pid = _spawn_through_fleet(
                    runtime_dir,
                    run_id,
                    spec_path,
                    run_directory / FLEET_SPAWN_ACK_NAME,
                )
            except BaseException:
                release_launch_reservation(reservation, only_when_unspawned=True)
                raise
            if reservation is not None:
                record_supervisor(reservation, pid)
            _confirm_supervisor_survived(pid, run_directory, run_id)
            _leave_dispatch_in_flight(run_id)
            return pid
    argv = _supervisor_argv(spec_path=spec_path)
    try:
        pid = _spawn_detached_supervisor(argv, run_directory / "supervisor.stderr.log")
    except BaseException:
        release_launch_reservation(reservation, only_when_unspawned=True)
        raise
    if reservation is not None:
        record_supervisor(reservation, pid)
    _confirm_supervisor_survived(pid, run_directory, run_id)
    _leave_dispatch_in_flight(run_id)
    return pid


def _spawn_detached_supervisor(argv: list[str], stderr_path: Path) -> int:
    """Start the supervisor under an intermediate that exits at once.

    A single ``Popen`` makes the supervisor the launcher's child, so the
    launcher's own end — a coordinator turn, a shell that returns — takes the
    supervisor with it. A short-lived intermediate runs here instead: it starts
    the supervisor in a session of its own, hands its pid back and exits, so the
    supervisor is reparented away from the launching process before it does any
    work. The returned pid leads its own session and process group — the group
    ``crew stop`` signals, with the worker spawned inside it.

    The intermediate is a fresh interpreter rather than an in-process ``fork``:
    the launcher may be threaded (the MCP server is one), where a forked child
    that runs Python is not safe. Every ``Popen`` here keeps ``close_fds=True``,
    so neither the supervisor nor the intermediate inherits the launcher's
    descriptors.
    """
    payload = json.dumps({"argv": list(argv), "stderr": str(stderr_path)})
    intermediate = subprocess.Popen(
        [sys.executable, "-c", _SUPERVISOR_LAUNCHER_SOURCE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        close_fds=True,
    )
    stdout, stderr = intermediate.communicate(f"{payload}\n")
    reported = stdout.strip()
    if not reported:
        raise CrewError(
            "the supervisor's launcher exited without reporting a pid"
            f"{_intermediate_failure_detail(stderr, intermediate.returncode)}"
        )
    return int(reported.splitlines()[0])


def _intermediate_failure_detail(stderr: str, returncode: int | None) -> str:
    """The exit status and stderr tail that explain a silent intermediate.

    An intermediate that prints no pid failed before it could start a
    supervisor, and its own stderr — which a caller cannot see once this
    recursive launch returns — is the only account of why. The last few lines
    carry the exception or the refusal.
    """
    status = "unknown" if returncode is None else str(returncode)
    lines = [line for line in stderr.strip().splitlines() if line.strip()]
    tail = " | ".join(lines[-3:])
    if tail:
        return f" (exit status {status}; stderr: {tail})"
    return f" (exit status {status})"


# The intermediate: start the supervisor from the argv it is handed and report
# the pid, then exit. Kept as a source string because it is run by a fresh
# interpreter, which is what keeps the launcher's own process image — and any
# lock a threaded launcher holds — out of the child.
_SUPERVISOR_LAUNCHER_SOURCE = """
import json
import subprocess
import sys

payload = json.loads(sys.stdin.readline())
with open(payload["stderr"], "ab") as errors:
    process = subprocess.Popen(
        payload["argv"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=errors,
        start_new_session=True,
        close_fds=True,
    )
print(process.pid, flush=True)
"""


def _worker_default_signals() -> None:
    """Give the worker the default signal dispositions the supervisor changed.

    The supervisor installs its own handlers for SIGTERM and SIGHUP, and the
    worker is spawned into the supervisor's signal environment. The worker must
    end on the group signal that stops it rather than carry a handler the
    supervisor needed for itself, so it starts with the defaults its launch
    would otherwise have had. The mask is cleared as well: the spawn runs with
    those signals blocked so a stop inside the window cannot be missed, and the
    child inherits the mask across the fork, so a worker that kept it would
    never see the stop the group sends it.
    """
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGHUP})
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGHUP, signal.SIG_DFL)


def _wait_status_from_returncode(returncode: int) -> int:
    """The wait status a ``Popen`` return code stands for.

    ``subprocess`` reports a signalled child as the negated signal number and an
    exited one as its code, while the supervisor's exit record is composed from
    the wait statuses ``os.waitpid`` returns. A status the startup poll
    collected is a ``Popen`` return code, so it is converted back at this
    boundary and the record is composed by the same path a reaped wait uses.
    """
    if returncode < 0:
        return -returncode
    return (returncode & 0xFF) << 8


class _WorkerPid(int):
    """A spawned worker's pid, carrying any exit its startup poll collected.

    The vanished-bind retry polls the worker it has just spawned, and a poll of
    a child that has exited collects its status. That status is then the only
    copy — the pid is no longer waitable — so it is carried rather than dropped:
    a supervisor waiting on such a pid gets ECHILD and writes an exit record
    naming neither a code nor a signal. The carrier stays an int because every
    other reader wants only the pid, and it must keep comparing and serialising
    as one.

    The ``Popen`` the pid came from is carried beside it, and for a sharper
    reason: ``subprocess`` reaps its own child from the handle's finaliser, so a
    supervisor that kept only the number would lose the wait status the moment
    the handle was collected — a worker that ended by signal would be recorded
    as ending by neither code nor signal. Holding the handle keeps the reap
    where the exit record is composed.
    """

    collected_wait_status: int | None
    process: subprocess.Popen | None

    def __new__(
        cls,
        pid: int,
        collected_wait_status: int | None = None,
        process: subprocess.Popen | None = None,
    ) -> _WorkerPid:
        worker_pid = super().__new__(cls, pid)
        worker_pid.collected_wait_status = collected_wait_status
        worker_pid.process = process
        return worker_pid


def _exit_a_handle_already_collected(pid: int) -> int | None:
    """The exit a ``Popen`` handle collected in its owner's place.

    ``subprocess.Popen`` calls ``os.waitpid`` for its own child when the handle
    polls or is finalised, so a wait by pid can find nothing left to collect.
    The status is not lost by that: the handle holds it, and the carrier this
    pid was spawned as is the only place the handle survives. A pid with no
    child the supervisor still holds — one read from the process table rather
    than spawned here — answers nothing, which is the honest reading for a
    child somebody else already collected.
    """
    process = getattr(pid, "process", None)
    returncode = getattr(process, "returncode", None)
    if returncode is None:
        return None
    return _wait_status_from_returncode(int(returncode))


class _PointerMissingError(CrewError):
    """The supervisor's first read found no live pointer for its run.

    Raised only around that read, so a launch failure can tell a pointer that
    went missing from a command that could not be run: the two want different
    recovery, and the message alone does not say which happened.
    """

    def __init__(self, run_id: str, path: Path, cause: CrewError) -> None:
        super().__init__(str(cause))
        self.run_id = run_id
        self.path = path


def _launch_failure_evidence(run_id: str, run_directory: Path) -> dict[str, Any]:
    """What stood on disk when the supervisor's launch failed before a worker.

    A launch that ends before it spawns leaves no stream, so the run directory
    and the admission handover are the whole of the evidence. Recording it at
    the failure is what lets a later reader name what removed the pointer
    instead of meeting the same unexplained refusal. The pointer carries no
    writer stamp of its own, so the nearest thing a reader can check is whether
    a deliberate discard was recorded for the run.
    """
    from reckon.crew.promotion import discard_recorded

    pointer = pointer_path(run_id)
    try:
        listing = sorted(path.name for path in run_directory.iterdir())
    except OSError:
        listing = []
    pointer_present = pointer.exists()
    phase: Any = None
    modified_ns: int | None = None
    if pointer_present:
        try:
            modified_ns = pointer.stat().st_mtime_ns
            phase = json.loads(pointer.read_text(encoding="utf-8")).get("phase")
        except (OSError, ValueError, AttributeError):
            phase = None
    handover = find_handover(run_id)
    admitted_by: dict[str, Any] | None = None
    handover_phase: Any = None
    if isinstance(handover, Mapping):
        handover_phase = handover.get("phase")
        admitted = handover.get("admitted_by")
        if isinstance(admitted, Mapping):
            admitted_by = dict(admitted)
    return {
        "pointer_path": str(pointer),
        "pointer_present": pointer_present,
        "pointer_phase": phase,
        "pointer_modified_at_ns": modified_ns,
        # The request the admission pass is holding for this run, either as a
        # pointer still at a waiting phase or as the handover it keeps for the
        # gap between releasing that pointer and publishing the launched one.
        "queued_pointer_present": bool(
            handover is not None or phase in ("queued", "held")
        ),
        "handover_present": handover is not None,
        "handover_phase": handover_phase,
        "admitting_pass": admitted_by,
        "discard_recorded": bool(discard_recorded(run_id)),
        "run_directory_listing": listing,
    }


def _launch_failure_detail(exc: BaseException, spec: Mapping[str, Any]) -> str:
    """The launch-failure record's detail, in the terms of what actually failed.

    A missing pointer and a command that cannot be run reach this boundary as
    the same kind of event and want opposite recoveries: one names a record a
    reader should go and look for, the other names a command and the PATH it was
    looked for on. The record keeps the exception's own type and message either
    way, so nothing a reader relied on is replaced by the branch.
    """
    cause = exc.__cause__ if isinstance(exc, _PointerMissingError) else None
    recorded = cause if cause is not None else exc
    base = f"worker did not spawn: {type(recorded).__name__}: {recorded}"
    if isinstance(exc, _PointerMissingError):
        return (
            f"{base}; the launch found no pointer at {exc.path} — it went missing "
            "after the dispatch wrote it and before this read"
        )
    if isinstance(exc, OSError):
        argv = [str(word) for word in (spec.get("plan") or {}).get("argv") or ()]
        command = argv[0] if argv else ""
        return (
            f"{base}; the command {command!r} could not be run — fix the command "
            f"and PATH (PATH={os.environ.get('PATH', '')})"
        )
    return base


def _worker_record_payload(
    spec: Mapping[str, Any],
    *,
    pid: int,
    attempt: int,
    launched_at: str,
    registered_at: str,
) -> dict[str, Any]:
    """The fields a run's worker record carries, composed in one place.

    Two sites write this record — the spawn retry, as each try starts, and the
    supervisor, once the spawn has returned — and a reader of the run directory
    cannot tell which wrote the copy it reads. Composing the fields here is what
    keeps the two from naming different things about the same worker.
    """
    return {
        "run_id": str(spec.get("run_id") or ""),
        "attempt": attempt,
        "pid": pid,
        "pid_start_time": _process_start_time(pid),
        "supervisor_pid": os.getpid(),
        "supervisor_pid_start_time": _process_start_time(os.getpid()),
        "launched_at": launched_at,
        "claim_registered_at": registered_at,
        "backend": str(spec["plan"].get("backend") or ""),
        "argv": list(spec["plan"].get("argv") or ()),
    }


def _worker_record_writer(
    spec: Mapping[str, Any],
) -> Callable[[subprocess.Popen], None] | None:
    """The writer that records the worker a spawn has just started.

    Called by the spawn retry as each try begins, so the run directory names its
    worker as soon as the worker exists instead of after the startup watch has
    run out its window.

    None when the spec names no run directory: a caller that reaches the spawn
    seam without a run to record into has nowhere to put the record, and the
    record belongs to a run, not to a spawn.
    """
    if not spec.get("run_directory"):
        return None
    run_directory = Path(str(spec["run_directory"]))
    run_id = str(spec.get("run_id") or "")
    attempt = int(spec.get("attempt") or 1)
    launched_at = str(spec.get("launched_at") or "")
    registered_at = _claim_registration_for_worker(run_directory, run_id)

    def record(process: subprocess.Popen) -> None:
        _write_attempt_artifact(
            run_directory,
            WORKER_RECORD_NAME,
            _worker_record_payload(
                spec,
                pid=process.pid,
                attempt=attempt,
                launched_at=launched_at,
                registered_at=registered_at,
            ),
            attempt=attempt,
        )

    return record


def _without_this_supervisor(record: Mapping[str, Any]) -> Mapping[str, Any]:
    """The pointer record with this supervisor's own pid removed.

    The launcher publishes the pid of the supervisor it just started, so a
    read taken inside that supervisor can find its own pid alive and refuse
    the launch it was started to make. The pid the refusal is about belongs to
    a worker, and this process is not one.
    """
    if record.get("pid") != os.getpid():
        return record
    cleared = dict(record)
    cleared.pop("pid", None)
    cleared.pop("pid_start_time", None)
    return cleared


class _SupersededSupervisorError(CrewError):
    """A delayed supervisor no longer owns the attempt it was asked to spawn."""


def _supervisor_spawn_worker(spec: Mapping[str, Any]) -> int:
    """Spawn the worker inside the supervisor's own process group.

    The answer names the pid and, when the spawn retry's startup poll already
    collected the worker's exit, carries that exit — as an ``_WorkerPid`` — so
    the supervisor writes it instead of waiting on a pid that has been reaped.

    The run's worker record is written here, as each try starts, rather than by
    the caller after this returns: the startup watch can hold a launch for its
    whole window, and the record is what a stop, a recovery sweep or any other
    reader reaches the worker through.
    """
    plan = spec["plan"]
    run_id = str(spec["run_id"])
    try:
        record = read_pointer(run_id)
    except CrewError as exc:
        # Marked at the read rather than inferred from the message later: this
        # is the one place a missing pointer becomes a launch failure, and the
        # record's recovery detail has to name the absence, not the PATH.
        raise _PointerMissingError(run_id, pointer_path(run_id), exc) from exc
    # Read before this launch writes its own worker record, so the only worker
    # the records can name is one an earlier attempt started. A second worker
    # beside a live one drives the same session in the same worktree, and the
    # two then rewrite the manifest from their own partial views. The reading
    # is the same owner the launcher's own refusal uses, so one read answers
    # for the run.
    from reckon.crew.recovery_liveness import live_worker_reading

    # The pointer names the attempt that was just started, so by the time the
    # supervisor runs its pid may already be this process: the launcher writes
    # it straight after the spawn. Asking about that pid would refuse every
    # launch, so the pointer's own pid is dropped and the read answers from the
    # run's worker record and its session instead.
    # A spec that names no run directory cannot be matched against a
    # reservation; the reading below still answers for the worker record.
    reserved_directory = spec.get("run_directory")
    if reserved_directory is not None:
        launch_attempt = int(spec.get("attempt") or 0)
        held = held_launch_reservation(
            Path(str(reserved_directory)),
            exclude_attempt=launch_attempt,
            before_attempt=launch_attempt or None,
        )
        if held is not None:
            raise _reservation_refusal(run_id, held)
    prior = _without_this_supervisor(record)
    holder = live_worker_reading(prior)
    if _launch_refused_by(prior, holder):
        raise CrewError(
            _live_worker_refusal(
                run_id,
                holder,
                "a launch that started now would run a second worker beside it; "
                "observe or stop it before launching again",
                prior,
            )
        )
    argv = [str(word) for word in plan["argv"]]
    step_placed = argv_uses_step(argv)
    environment = _worker_runtime_environment(
        plan.get("environment") or {},
        run_id=str(spec["run_id"]),
        manifest_path=_recorded_manifest_path(record, str(spec["run_id"])),
        attempt_started_at=_utc_now(),
        coordinator_session=coordinator_session(record),
        claude_headers=str(plan.get("dialect") or "") == "claude",
        placed_step=step_placed,
        omp_headers=str(plan.get("dialect") or "") == "omp",
    )
    environment = step_launch_environment(
        environment, argv, run_directory=spec["run_directory"]
    )

    writer = _worker_record_writer(spec)

    def attempt() -> subprocess.Popen:
        with _pointer_lock(run_id):
            current = read_pointer(run_id)
            current_attempt = int(current.get("attempt") or 1)
            spawning_attempt = int(spec.get("attempt") or current_attempt)
            # The pointer names the attempt the run's newest launch published,
            # and its ``attempt_started_at`` is that launch's own instant. A
            # pointer stamp later than this spec's belongs to a launch made
            # after this one was built, so this supervisor is superseded.
            # An earlier stamp is the identity a launch published before this
            # one took the pointer's own attempt number: a resume starts its
            # supervisor before it rewrites the pointer, so the pointer still
            # carries the dispatch-time stamp while that supervisor runs, and
            # the launch now holding the run's attempt supersedes it. Comparing
            # the two stamps for difference rather than order refused every
            # such launch, leaving the run unlaunchable.
            current_started_ns = _iso_stamp_to_ns(
                str(current.get("attempt_started_at") or "")
            )
            spawning_started_ns = _iso_stamp_to_ns(
                str(spec.get("attempt_started_at") or "")
            )
            if current_started_ns is not None and spawning_started_ns is not None:
                superseded = current_started_ns > spawning_started_ns
            else:
                # An unreadable stamp cannot be placed in order, so a pointer
                # naming a different instant is still taken as another launch's
                # identity rather than this one's.
                superseded = bool(
                    current.get("attempt_started_at")
                    and spec.get("attempt_started_at")
                    and current["attempt_started_at"] != spec["attempt_started_at"]
                )
            if current.get("phase") == "queued" or (
                current_attempt >= spawning_attempt and superseded
            ):
                raise _SupersededSupervisorError(
                    f"run {run_id!r} no longer names this supervisor's launch attempt"
                )
            prior = _without_this_supervisor(current)
            holder = live_worker_reading(prior)
            if _launch_refused_by(prior, holder):
                raise CrewError(
                    _live_worker_refusal(
                        run_id,
                        holder,
                        "a launch that started now would run a second worker beside it; "
                        "observe or stop it before launching again",
                        prior,
                    )
                )
            with (
                open(str(spec["prompt_path"]), "rb") as stdin,
                open(str(spec["log_path"]), "wb") as stdout,
                open(str(spec["stderr_path"]), "wb") as stderr,
            ):
                process = subprocess.Popen(
                    argv,
                    cwd=plan.get("cwd"),
                    env=_worker_process_environment(
                        environment,
                        dialect=str(plan.get("dialect") or ""),
                    ),
                    stdin=stdin,
                    stdout=stdout,
                    stderr=stderr,
                    start_new_session=False,
                    # The worker must start with the default signal dispositions
                    # rather than the supervisor's own handlers, so a stop aimed at
                    # the group ends the worker. This runs in the supervisor's
                    # single-threaded child as it starts.
                    preexec_fn=_worker_default_signals,  # noqa: PLW1509
                )
                # The worker is the process the job can afford to lose, so it
                # takes a strictly higher OOM score than the services that
                # spawned it. The parent raises the child's adjustment: an
                # unprivileged process may always raise another's, and the
                # child keeps it across the exec into its harness, and its own
                # children inherit it.
                oom_priority.claim_worker(process.pid)
                # Recovery takes the same lock, so it sees either no spawn or its
                # receipt. A delayed supervisor re-reads the attempt before spawning.
                if writer is not None:
                    writer(process)
                from reckon.crew.stage_receipts import note_review
                note_review(current, "review_admitted", at=str(spec.get("launched_at") or "") or None)
                note_review(current, "review_started")
                return process

    process = _spawn_worker_retrying_a_vanished_bind(
        attempt,
        argv=argv,
        stderr_path=Path(str(spec["stderr_path"])),
        log_path=Path(str(spec["log_path"])),
    )
    # A poll of a child that has already exited collects its status, and the
    # retry's startup check is such a poll. The status is carried on the pid
    # from here: the child is no longer waitable, so a supervisor that only
    # held the pid would record neither its code nor its signal.
    collected = getattr(process, "returncode", None)
    return _WorkerPid(
        process.pid,
        None if collected is None else _wait_status_from_returncode(collected),
        process,
    )


def _plan_composed_the_fence(plan: _backends.LaunchPlan | None) -> bool:
    """Whether a launch plan's argv carries the fence wrapper.

    The fence is composed inside the plan builder and only for a cli launch
    that asked for it, so the fact is read from the composed argv rather than
    from the request to compose one. A launch that composed no fence — an
    in-harness lane, whose plan is absent here, or any lane whose argv is a
    bare harness — is not fenced, and its boundary check keeps the full scan of
    every registered worktree, because nothing stopped it writing elsewhere.
    """
    return plan is not None and bool(_harness_behind_the_fence(plan.argv))


def _boundary_snapshot_roots(
    repo_root: Path, worktree: Path | None, *, fenced: bool
) -> list[Path] | None:
    """The trees a boundary snapshot reads, or None for the full registry.

    A fenced run reads only its own worktree and the main checkout. A run that
    was not fenced keeps the full registry scan, because nothing stopped it
    from writing elsewhere.
    """
    if not fenced or worktree is None:
        return None
    return _boundary_tree_roots(repo_root, worktree)


def _write_boundary_tree_snapshot(
    run_directory: Path,
    repo_root: Path,
    *,
    worktree: Path | None = None,
    fenced: bool = False,
) -> dict[str, Any]:
    """Write the boundary baseline into the run directory and return it.

    The snapshot is a boundary baseline: it must follow dispatch's own writes
    and predate any write the worker makes in another tree. A snapshot that
    raises is recorded and the launch continues — a scan failure must never
    kill a worker nor turn a launch into a refusal. The write never creates the
    run directory, so a baseline racing a discard is dropped rather than
    bringing a discarded run back into existence.

    Both launch lanes write this one artifact. A spawned run's supervisor takes
    it after dispatch's writes and before the worker's spawn; a delegated run
    spawns nothing, so dispatch takes it inline, in the same last
    repository-facing step. Promotion reads it from the run directory either
    way, so a stray uncommitted edit in another tree is refused for both.

    A fenced launch reads only the run's own worktree and the main checkout;
    the rest of the worktree registry is a write the fence already refused.
    """
    try:
        snapshot: dict[str, Any] = _repository_tree_snapshot(
            repo_root,
            roots=_boundary_snapshot_roots(repo_root, worktree, fenced=fenced),
        )
    except Exception as exc:  # noqa: BLE001 - a scan failure never kills a launch
        snapshot = {"available": False, "detail": f"{type(exc).__name__}: {exc}"}
    _supervisor_write(run_directory / TREE_SNAPSHOT_NAME, snapshot)
    return snapshot


def _supervisor_tree_snapshot(spec: Mapping[str, Any]) -> None:
    """Write the boundary snapshot, or its failure, into the run directory."""
    worktree_value = str(spec.get("worktree") or "").strip()
    _write_boundary_tree_snapshot(
        Path(str(spec["run_directory"])),
        Path(str(spec["repo"])),
        worktree=Path(worktree_value) if worktree_value else None,
        fenced=bool(spec.get("fenced")),
    )


# The harness scratch an attempt builds for its own process, which nothing
# reads once that process ends: the client's plugin catalog and download cache
# under its run-owned home, and the per-run cache the worktree's library stack
# fills. They are removed as the attempt's exit record is written, so a
# directory that outlives its run does not carry them. The client's session
# tree that a resume reads is deliberately not listed here and survives.
ATTEMPT_HARNESS_CACHES: tuple[str, ...] = (
    "codex-home/cache",
    "codex-home/plugins",
    "cache",
)


def _remove_attempt_harness_caches(
    run_directory: Path, *, attempt: int
) -> list[dict[str, Any]]:
    """Remove the harness caches an exited attempt left, returning what went.

    Bound to the writing of an attempt's exit record rather than to the
    presence of that record, so an attempt that exits removes only the caches
    it built. A later attempt of the same run fills the same paths, so the
    removal runs only while the attempt being recorded is still the run's
    current one: a record written late, after a newer attempt has started, must
    leave that newer attempt's caches alone. A run naming no current attempt
    yields no attempt to remove for, so nothing goes. A removal that fails
    leaves the path in place rather than raising, since a surviving cache must
    not cost the run its exit record.
    """
    if not _attempt_is_current(run_directory, attempt):
        return []
    removed: list[dict[str, Any]] = []
    for relative in ATTEMPT_HARNESS_CACHES:
        target = run_directory / relative
        try:
            if target.is_symlink():
                size = 0
                target.unlink()
            elif target.is_dir():
                size = tree_size_bytes(target)
                shutil.rmtree(target)
            else:
                continue
        except OSError:
            continue
        removed.append({"path": str(target), "bytes": size})
    return removed


def _supervisor_exit_record(
    *,
    run_id: str,
    attempt: int,
    worker_pid: int | None,
    launched_at: str,
    status: int | None,
    run_directory: Path,
    ended_pids: list[int] | None = None,
    forced_exit: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose the one record written for a worker's exit or launch failure.

    The attempt's harness caches are removed here, on the record's own write,
    and the paths and sizes that went are carried on the record so a reader can
    see what left with the attempt.
    """
    removed_caches = _remove_attempt_harness_caches(run_directory, attempt=attempt)
    paths = stream_paths_newest_first(run_directory)
    count, last_type = _stream_record_facts(paths)
    record: dict[str, Any] = {
        "run_id": run_id,
        "attempt": attempt,
        "recorded_by": "supervisor",
        "worker_pid": worker_pid,
        "launched_at": launched_at,
        "exited_at": _utc_now(),
        "stream_records_seen": count,
        "last_record_type": last_type,
        # A worker that wrote no byte of its stream reached no model: that is a
        # launch failure, and it wants a different recovery from a death while
        # working, so the two are distinguished on the record itself.
        "ended_during": "launch" if count == 0 else "working",
        # The pids the supervisor's own signals reached before writing this
        # record, so a reader can see the run's tree was ended rather than
        # guessing from the single worker pid.
        "ended_pids": list(ended_pids or []),
        # The harness caches this attempt built and this record's write
        # removed, each with the size it held, so what left with the attempt is
        # on the attempt's own record rather than inferred from disk.
        "removed_harness_caches": removed_caches,
    }
    if status is None:
        record.update({"exit_code": None, "signal": None, "signal_name": None})
    else:
        record.update(_wait_status_record(os.waitstatus_to_exitcode(status)))
    if forced_exit:
        record["forced_exit"] = dict(forced_exit)
    return record


def _record_launch_abandoned_before_spawn(
    spec: Mapping[str, Any],
    run_directory: Path,
    *,
    attempt: int,
    launched_at: str,
) -> None:
    """Write the one launch-failure record for a stop that ended the launch.

    A stop that arrives before the worker exists abandons the launch, so none
    is spawned. The record is still written, because the run directory outlives
    the pointer a discard removes and a reader needs to tell this launch from a
    worker that started and died.
    """
    exit_record = _supervisor_exit_record(
        run_id=str(spec.get("run_id") or ""),
        attempt=attempt,
        worker_pid=None,
        launched_at=launched_at,
        status=None,
        run_directory=run_directory,
    ) | {"detail": "crew stop arrived before the worker was spawned"}
    _write_attempt_artifact(
        run_directory,
        EXIT_RECORD_NAME,
        exit_record,
        attempt=attempt,
    )
    _publish_stored_phase(spec, ended=True, exit_record=exit_record)


def _stop_is_requested(flag: threading.Event, blocked: set[int]) -> bool:
    """Whether a stop has arrived, including one the signal mask is holding.

    A blocked SIGTERM or SIGHUP is not delivered, so its handler cannot run and
    the flag cannot be set; the signal stays pending and is the only observable
    a stop leaves while the mask is applied. Both are read here so a stop
    delivered either before the mask or inside the window it guards is seen.
    """
    return flag.is_set() or bool(signal.sigpending() & blocked)


def _record_stop_before_spawn() -> threading.Event:
    """Install the supervisor's stop handler and return the flag it sets.

    The supervisor starts in its own session, so ``crew stop`` reaches it as a
    group signal — the same signal that must end the worker. It cannot take the
    default disposition for SIGTERM or SIGHUP, or a stop delivered after the
    spawn would take the supervisor down before it recorded the exit the stop
    caused. It cannot ignore them either: an ignored stop is reported as done
    while the supervisor goes on to spawn that stop's worker. The handler
    records the request and lets the supervisor finish its snapshot, and the
    pre-spawn launch is abandoned when the flag is set.
    """
    requested = threading.Event()

    def record(_signum: int, _frame: Any) -> None:
        requested.set()

    signal.signal(signal.SIGTERM, record)
    signal.signal(signal.SIGHUP, record)
    return requested


def _record_is_this_attempt(record: Mapping[str, Any], spec: Mapping[str, Any]) -> bool:
    """Whether a live pointer still names the attempt this supervisor runs as."""
    if record.get("phase") == "queued":
        return False
    if (
        record.get("attempt_started_at")
        and spec.get("attempt_started_at")
        and record["attempt_started_at"] != spec["attempt_started_at"]
    ):
        return False
    try:
        return int(record.get("attempt") or 1) == int(spec.get("attempt") or 1)
    except (TypeError, ValueError):
        return False


def _started_phase(record: Mapping[str, Any]) -> str:
    """``working`` for a pointer the launcher left at a pre-spawn label, else ""."""
    from reckon.crew.recovery import _PRE_SPAWN_PHASES

    return "working" if str(record.get("phase") or "") in _PRE_SPAWN_PHASES else ""


def _delivered_phase(
    record: Mapping[str, Any], exit_record: Mapping[str, Any] | None
) -> str:
    """The phase a finished worker's own delivery supports, or "" when none does.

    A delivered manifest is the worker's own verdict, so its terminal status is
    the phase the pointer should carry. A worker that reached no model at all —
    the exit record says it ended during launch — is a launch failure rather
    than a run that stopped mid-turn. Anything else, including a worker that
    exited after only a partial report, keeps the phase the spawn wrote.
    """
    from reckon.crew.reports import TERMINAL_MANIFEST_STATUSES, parse_manifest

    manifest = Path(str(record.get("manifest_path") or ""))
    try:
        status = str(
            parse_manifest(
                manifest.read_text(encoding="utf-8"), path=str(manifest)
            ).get("status")
            or ""
        )
    except (OSError, ValueError):
        status = ""
    if status in TERMINAL_MANIFEST_STATUSES:
        return status
    if (
        exit_record is not None
        and str(exit_record.get("ended_during") or "") == "launch"
    ):
        return LAUNCH_FAILED_PHASE
    return ""


def _publish_stored_phase(
    spec: Mapping[str, Any],
    *,
    ended: bool,
    exit_record: Mapping[str, Any] | None = None,
) -> None:
    """Rewrite the live pointer's stored phase from the run's own evidence.

    The launcher writes ``starting`` and nothing else, so without this the
    stored phase a reader sees — the follower's re-arm replay, the MCP views, a
    peer's tooling — stays the pre-spawn label for the whole life of the run.
    The supervisor is the only process that touches the pointer while the run is
    alive, so the advance is written here: ``working`` once the worker is
    spawned, and the delivered phase once the worker has exited.

    A pointer that is gone — a discard took it — is left gone rather than
    recreated, and a pointer whose attempt has moved on belongs to that attempt.
    """
    run_id = str(spec.get("run_id") or "")
    if not run_id:
        return

    with _pointer_lock(run_id):
        try:
            record = read_pointer(run_id)
        except CrewError:
            return
        if not _record_is_this_attempt(record, spec):
            return
        phase = (
            _delivered_phase(record, exit_record) if ended else _started_phase(record)
        )
        if phase:
            record["phase"] = phase
        # A launch failure is not a delivery: the worker reached no model, so
        # it produced no head for a review brief to name.
        delivered_status = phase if ended and phase != LAUNCH_FAILED_PHASE else ""
        if not ended:
            try:
                worker = json.loads(
                    (run_dir(run_id) / WORKER_RECORD_NAME).read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                worker = {}
            if isinstance(worker, Mapping):
                for key in ("claim_registered_at", "launched_at"):
                    if worker.get(key):
                        record[key] = worker[key]
        _write_existing_pointer(run_id, record)

    if delivered_status:
        if delivered_status == "complete":
            from reckon.crew.stage_receipts import record_stage
            record_stage(run_id, "delivery_recorded")
        # The run's review brief is composed where its delivery is recorded, so
        # a reader opening it is told the revision this run actually delivered.
        # A dispatch writes one when it is composed for a review; a resumed run
        # and a run whose obligations a coordinator deferred can both reach a
        # delivery that no dispatch ever follows, and either then leaves a
        # brief naming an older head or no brief at all. The pointer is read
        # after the phase write, outside the lock, because composing the brief
        # asks the run's tree for its head. A brief must never take a delivery
        # down, so a composition that raises leaves the phase written.
        try:
            from reckon.crew.recovery_review_subject import (
                write_delivered_run_review_brief,
            )

            write_delivered_run_review_brief(record)
        except Exception:  # noqa: BLE001, S110 - the delivered phase is written
            pass


# A worker whose manifest reaches one of these has delivered its verdict and
# will do no more work, so the supervisor stops waiting for it and ends it. The
# terminal ``blocked`` is excluded on purpose: a blocked run is resumed in
# place, and its process and disposable identity are kept for that resume.
# ``in-progress`` is non-terminal and is waited on as before.
_WORKER_DONE_MANIFEST_STATUSES = frozenset({"complete", "failed"})

# The env var a test (or an operator) shortens the grace with. The default
# bounds how long a finished worker may hold its slot before the supervisor
# ends it; a worker whose manifest is complete or failed should exit at once,
# so the grace covers only the flush between the manifest write and the exit.
TERMINAL_MANIFEST_GRACE_ENV = "RECKON_WORKER_TERMINAL_GRACE_SECONDS"
TERMINAL_MANIFEST_GRACE_DEFAULT = 30.0
# How often the supervisor rechecks a manifest while it waits for the worker.
# Coarse on purpose: the file lives on shared storage, and a manifest the
# worker has not written again cannot have changed its status, so poll often
# enough to notice a delivery inside its exit bound without reading the
# manifest across the whole life of every worker.
_WORKER_MANIFEST_POLL_SECONDS = 3.0
_STEP_START_SETTLE_SECONDS = 30.0
# How long a worker gets to end on the grace signal before the supervisor
# escalates to SIGKILL, so a worker ignoring SIGTERM cannot hold the slot.
_WORKER_GRACE_KILL_SECONDS = 10.0
# How long a worker gets to end after ``crew stop`` reaches its process group
# before the supervisor escalates to SIGKILL. The stop signal is already
# delivered to the worker; the grace only covers the flush between receiving it
# and exiting. Without a bound here, a worker that ignores the stop holds the
# supervisor for as long as the worker itself lives.
STOP_GRACE_ENV = "RECKON_WORKER_STOP_GRACE_SECONDS"
STOP_GRACE_DEFAULT = _WORKER_GRACE_KILL_SECONDS
# A manifest's mtime must rest for this long before its terminal status counts
# as a delivery. A worker writes its manifest line by line, so it passes through
# states where the status line already reads terminal while the list fields
# below it are still being written; signalling on such a read is what cut a
# manifest off mid-path near the deadline — wrote complete, then kept writing,
# and the grace expired against the half-written file.
_WORKER_MANIFEST_QUIET_SECONDS = 3.0
# The overall ceiling on deferring a signal. A whole terminal manifest that
# will not rest — its mtime keeps advancing, so the quiet period is never met —
# may defer its signal for at most this long; past it the whole read the
# supervisor holds is taken as the delivery. An incomplete manifest is never
# signalled on, at the ceiling or before it.
_WORKER_MANIFEST_CEILING_SECONDS = 30.0


def _terminal_manifest_grace_seconds() -> float:
    """The grace a finished worker is given to exit on its own, in seconds.

    An override can shorten the grace but cannot extend the terminal run's
    lifetime past its bound. Signal escalation and reaping have their own time
    reserved after this grace.
    """
    return min(
        TERMINAL_MANIFEST_GRACE_DEFAULT,
        read_duration_override(
            TERMINAL_MANIFEST_GRACE_ENV, TERMINAL_MANIFEST_GRACE_DEFAULT, 0, True
        ),
    )


def _stop_grace_seconds() -> float:
    """The grace a stopped worker is given to exit before it is killed.

    Read from the environment so a test can shorten it, and floored at zero so
    a nonsensical value degrades to an immediate end rather than to no bound.
    """
    return read_duration_override(STOP_GRACE_ENV, STOP_GRACE_DEFAULT, 0, True)


def _supervisor_manifest_path(run_id: str) -> Path:
    """The manifest the supervisor watches for its run's terminal verdict.

    Read from the live pointer, whose manifest path the launcher wrote; a
    pointer already gone (a discard took it) falls back to the run directory,
    so the watch names a path rather than raising.
    """
    try:
        record: Mapping[str, Any] = read_pointer(run_id)
    except CrewError:
        record = {}
    return Path(_recorded_manifest_path(record, run_id))


def _worker_manifest_done_status(manifest_path: Path) -> str:
    """The done status a delivered manifest carries, or "" for none yet.

    A manifest that is absent, unreadable, still carries the dispatch
    template's placeholder or names a status the supervisor waits on all read
    as "" — the worker is still working, or has declared a wait, and is left
    to its own exit.
    """
    from reckon.crew.reports import manifest_status_is_template, parse_manifest

    try:
        text = manifest_path.read_text(encoding="utf-8")
    except OSError:
        return ""
    try:
        status = str(parse_manifest(text, path=str(manifest_path)).get("status") or "")
    except ValueError:
        return ""
    status = status.strip().lower()
    if not status or manifest_status_is_template(status):
        return ""
    return status if status in _WORKER_DONE_MANIFEST_STATUSES else ""


def _worker_manifest_is_whole(manifest_path: Path) -> bool:
    """Whether every list field on the manifest closes its bracket.

    The tolerant reader accepts a value and splits it, so a ``changed_paths:
    [a, b, c`` line cut off mid-path still parses to a done manifest with a
    plausible list — the shape a worker at its pen passes through. A list field
    whose raw value opens a ``[`` must close it before the manifest counts as
    delivered; an unbalanced bracket is a write in progress, not a delivery.

    A field written in the block form (a bare key over ``- item`` lines) carries
    no bracket to check; the quiet period, not this check, is what covers it.
    """
    from reckon.crew.reports import _MANIFEST_LIST_KEYS

    keys = _MANIFEST_LIST_KEYS
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except OSError:
        return False
    for raw in text.splitlines():
        line = raw.strip()
        match = re.match(
            r"^(?:[-*]\s+)?(?:\*\*)?(?P<key>[a-z][a-z0-9_-]*)\s*:\s*(?P<value>.*)$",
            line,
            re.IGNORECASE,
        )
        if not match:
            continue
        if match.group("key").lower().replace("-", "_") not in keys:
            continue
        value = match.group("value").strip().strip("*").strip()
        if "[" in value and value.count("[") != value.count("]"):
            return False
    return True


def _iso_stamp_to_ns(stamp: str) -> int | None:
    """An ISO-8601 instant as epoch nanoseconds, or None for an unreadable one."""
    parsed = parse_utc(stamp)
    if parsed is None:
        return None
    return int(parsed.timestamp() * 1_000_000_000)


def _attempt_started_ns(
    spec: Mapping[str, Any], record: Mapping[str, Any], supervisor_started_at: str
) -> int | None:
    """The current attempt's own start, as epoch nanoseconds.

    The spec is authoritative — it is written by the launch that started this
    supervisor — and the pointer is the fallback for a spec that omits the
    field. The supervisor's own launch instant is the last resort before the
    clock is unreadable.
    """
    for stamp in (
        spec.get("attempt_started_at"),
        record.get("attempt_started_at"),
        supervisor_started_at,
    ):
        if not stamp:
            continue
        parsed = _iso_stamp_to_ns(str(stamp))
        if parsed is not None:
            return parsed
    return None


def _supervisor_manifest_baseline_ns(
    run_id: str, spec: Mapping[str, Any], *, supervisor_started_at: str = ""
) -> int:
    """The manifest generation this attempt may call its own.

    A resumed run keeps its manifest path, so the previous attempt's delivered
    manifest is still on disk when the new worker starts, carrying an mtime from
    before this attempt began. A generation recorded on the pointer at dispatch
    time predates that manifest, so honouring it alone would read the stale
    manifest as this attempt's delivery. The baseline is therefore never earlier
    than the attempt's own start: a recorded generation counts only when it is
    at or after that start, which is the floor. A manifest written before this
    attempt began cannot count as its delivery.

    When the attempt clock is unreadable everywhere, the recorded generation is
    taken as before — a manifest is then treated as delivery, the pre-existing
    behaviour rather than a regression.
    """
    try:
        record: Mapping[str, Any] = read_pointer(run_id)
    except CrewError:
        record = {}
    baseline: int | None = None
    recorded = record.get("manifest_baseline_mtime_ns")
    if recorded is not None:
        try:
            baseline = int(recorded)
        except (TypeError, ValueError):
            baseline = None
    started_ns = _attempt_started_ns(spec, record, supervisor_started_at)
    if started_ns is None:
        return baseline if baseline is not None else 0
    if baseline is None:
        return started_ns
    return max(baseline, started_ns)


def _record_ended(accumulator: list[int] | None, ended: list[int]) -> None:
    """Append the pids a signal reached, preserving first-seen order."""
    if accumulator is None:
        return
    for pid in ended:
        if pid not in accumulator:
            accumulator.append(pid)


STEP_WAIT_CEILING_SECONDS = 600.0

# How old a reservation naming a live process, with no supervisor recorded and
# no worker record for its attempt, must be before it stops holding the run.
# Below the bound the reserving process is taken at its word: a launch slowed by
# storage is never reclaimed mid-flight, and a door waiting for a scheduler slot
# is still a launch. Above it the launch never reached its worker — the admitted
# case here sat in that state for 1 h 50 min with nothing retried — so the run
# becomes launchable again and the fence in the supervisor start keeps the two
# from sharing one worktree.
UNREACHED_LAUNCH_BOUND_SECONDS = 1800.0
STEP_WAIT_RECORD_NAME = "step-wait.json"


def _record_step_wait(run_directory: Path, client_pid: int) -> None:
    """Preserve the step's live processes and wait channels without ending it."""
    from reckon.crew.process_signal import _running_descendants, _step_worker_identity

    identity = _step_worker_identity(run_directory)
    step = identity[0] if identity else None
    task_pid = identity[1] if identity else None
    pids = [client_pid]
    if identity and _process_start_time(task_pid) == identity[2]:
        pids.extend(_running_descendants(task_pid))
    listing = ""
    listing_error = ""
    if step:
        try:
            result = subprocess.run(
                ["scontrol", "listpids", step],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            listing = result.stdout
            listing_error = result.stderr.strip()
            for line in listing.splitlines():
                first = line.split()[:1]
                if first and first[0].isdigit():
                    pids.append(int(first[0]))
        except (OSError, subprocess.TimeoutExpired) as exc:
            listing_error = str(exc)
    processes = []
    for process_pid in dict.fromkeys(pids):
        proc = Path("/proc") / str(process_pid)
        try:
            stat = (proc / "stat").read_text()
            fields = stat.rpartition(")")[2].split()
            processes.append(
                {
                    "pid": process_pid,
                    "comm": (proc / "comm").read_text().strip(),
                    "state": fields[0],
                    "ppid": int(fields[1]),
                    "wchan": (proc / "wchan").read_text().strip(),
                }
            )
        except (OSError, IndexError, ValueError):
            continue
    _supervisor_write(
        run_directory / STEP_WAIT_RECORD_NAME,
        {
            "observed_at": _utc_now(),
            "step": step,
            "client_pid": client_pid,
            "task_pid": task_pid,
            "processes": processes,
            "listpids_error": listing_error,
        },
    )


def _attempt_ending_receipt(
    record: Mapping[str, Any], attempt: Mapping[str, Any]
) -> bool:
    """Whether this attempt holds the exit receipt its own ending wrote.

    The supervisor that ends an attempt writes ``attempt-<n>-exit.json`` for it,
    and the canonical ``exit.json`` is cleared before every launch, so either
    file naming this attempt is proof the attempt has ended. A phase word is not:
    measured on 15 November, eight resumed attempts were signalled as terminal
    runs while working, because a writer had restored ``complete`` — the word
    their earlier delivery left — onto the live attempt's pointer. The receipt is
    immutable and belongs to one attempt; the word belongs to whoever wrote it
    last. Both files are read through the one owner of that payload,
    ``_run_exit_record``, under its strict reading, so this guard and every other
    reader of an attempt's end cannot answer on different terms.
    """
    from reckon.crew.recovery_liveness import _run_exit_record

    try:
        number = max(1, int(attempt.get("attempt") or 1))
    except (TypeError, ValueError):
        return False
    for name in (f"attempt-{number}-{EXIT_RECORD_NAME}", EXIT_RECORD_NAME):
        receipt = _run_exit_record(record, name, require_run_id=True)
        if receipt is None:
            continue
        try:
            recorded = int(receipt["attempt"])
        except (TypeError, ValueError, KeyError):
            continue
        if recorded == number:
            return True
    return False


def _terminal_attempt_phase(run_directory: Path, attempt: Mapping[str, Any]) -> str:
    """The current attempt's terminal pointer phase, or an empty string."""
    try:
        pointer = read_pointer(run_directory.name)
    except CrewError:
        return ""
    phase = str(pointer.get("phase") or "")
    if phase not in _TERMINAL_RUN_PHASES:
        return ""
    if not _record_is_this_attempt(pointer, attempt):
        return ""
    # The two words a delivery writes are this module's own delivery statuses,
    # read here from the owner rather than restated beside the guard.
    if phase in _WORKER_DONE_MANIFEST_STATUSES and not _attempt_ending_receipt(
        pointer, attempt
    ):
        # The word arrived from somewhere other than this attempt's ending, so
        # this attempt has not delivered and the phase describes an earlier one.
        return ""
    return phase


def _reopen_a_live_attempt_phase(
    run_directory: Path, attempt: Mapping[str, Any]
) -> None:
    """Restore a live attempt's phase to ``working`` when a stale word reads as
    its delivery.

    A run resumed for a repair round carries the delivered ``complete`` its
    earlier attempt left on the pointer until its own next delivery, and any
    writer that restores that word makes the live attempt read as finished to
    every reader — the reaper that ends it, the pane that draws it, the
    obligations view that offers it remedies. The worker is live in this
    process's own charge and has made no delivery, so the word is restored to
    the phase the resume wrote, exactly as a fold reopens a resumed attempt.
    ``stopped`` and ``interrupted`` are left alone: they are deliberate facts
    about the run rather than words a delivery leaves behind.
    """
    try:
        mtime_ns = pointer_path(run_directory.name).stat().st_mtime_ns
    except OSError:
        return
    if attempt.get("reopened_pointer_mtime_ns") == mtime_ns:
        # The pointer has not been written since the last look, so the word it
        # carried then is the word it carries now: there is nothing to restore
        # and no reason to take the lock.
        return
    try:
        held = _pointer_lock(run_directory.name, blocking=False)
        with held:
            try:
                record = read_pointer(run_directory.name)
            except CrewError:
                return
            attempt["reopened_pointer_mtime_ns"] = mtime_ns
            if str(record.get("phase") or "") not in _WORKER_DONE_MANIFEST_STATUSES:
                return
            if not _record_is_this_attempt(record, attempt):
                return
            if _attempt_ending_receipt(record, attempt):
                return
            record["phase"] = "working"
            _write_existing_pointer(run_directory.name, record)
    except (PointerLockHeldError, OSError, CrewError, ValueError):
        # A held lock belongs to a writer that is changing the pointer already,
        # and the next poll reads what it wrote. Nothing here may wait on it.
        return


def _reap_worker_on_its_terminal_manifest(
    pid: int,
    *,
    run_directory: Path,
    manifest_path: Path,
    grace_seconds: float,
    baseline_ns: int,
    stop_requested: threading.Event | None = None,
    stop_grace_seconds: float = 0.0,
    ended_pids: list[int] | None = None,
    terminal_state: dict[str, Any] | None = None,
) -> int | None:
    """Collect a worker's exit, ending it once its manifest is delivered or a stop arrives.

    A worker that delivered (a complete or failed manifest) and then kept
    running holds its run's slot long after its work was finished. The
    supervisor notices the delivery, gives the worker the grace period to exit
    on its own, and then ends its process — writing the sender record before it
    signals, so the signal is attributable to the run's own directory.

    A delivery is a manifest this attempt wrote that reads as a done status,
    parses in full with every list field closed, and has rested without a write
    for the quiet period. A manifest that is still being written — its mtime
    advancing, or a list field whose bracket is not yet closed — is a worker at
    its pen, and the supervisor defers to the next poll rather than signal a
    half-written record. A manifest that reads non-terminal, or blocked (kept
    for resume), is waited on as before, and so is a worker that rewrites a done
    manifest back to a non-done status: withdrawing the delivery clears the
    deadline it had set. A done manifest that reads whole but will not rest
    cannot defer its signal forever: past the overall ceiling the supervisor
    takes the whole read it holds as the delivery. An incomplete manifest is
    never signalled on, at the ceiling or before it. Returns the wait status, or
    ``None`` when the child was already reaped elsewhere.

    A recorded stop asks the run's processes to end, then escalates after
    ``stop_grace_seconds``. For a step-placed worker the signals reach only
    processes beneath bwrap; the task and srun client remain alive until the
    sandbox exits. The supervisor has no deadline on that wait. Once it has
    waited ten minutes after delivery it records the step's processes and wait
    channels, then keeps waiting.

    The manifest is stat'd each poll; its status and wholeness are read only
    when its mtime has advanced past the attempt's baseline and changed since
    the last read, so an unchanged manifest is never reparsed and a manifest
    left by a previous attempt — a resumed run's own complete record — is not
    mistaken for this attempt's delivery.

    A pointer already in a terminal phase is independently authoritative: its
    exit deadline does not move when the manifest is rewritten. The clock and
    signal receipt belong to the attempt and are carried through waits on
    adopted children, so a child never receives a fresh grace after its parent
    exits.
    """
    seen_mtime_ns: int | None = None
    written_at: float | None = None
    terminal_at: float | None = None
    is_done = False
    is_whole = False
    deadline: float | None = None
    terminal_state = {} if terminal_state is None else terminal_state
    signalled_at: float | None = terminal_state.get("signalled_at")
    stop_deadline: float | None = None
    stop_killed = False
    pending_step_since: float | None = None
    pending_step_resolution: str | None = None
    wait_started_at: float | None = None
    long_wait_recorded = False
    while True:
        try:
            waited_pid, status = os.waitpid(pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            return _exit_a_handle_already_collected(pid)
        if waited_pid == pid:
            return status
        now = time.monotonic()
        phase = _terminal_attempt_phase(run_directory, terminal_state)
        if phase:
            terminal_state.setdefault("deadline", now + TERMINAL_MANIFEST_GRACE_DEFAULT)
            terminal_state.setdefault("phase", phase)
        else:
            # A delivered word this attempt did not earn is a fact the resume
            # has already answered: the worker is in this process's charge and
            # has made no delivery, so the run reads as working again rather
            # than as a finished attempt with a live process.
            _reopen_a_live_attempt_phase(run_directory, terminal_state)
        if (
            stop_requested is not None
            and stop_deadline is None
            and not stop_killed
            and (
                pending_step_resolution is None
                or (run_directory / "step-task.txt").exists()
            )
            and stop_requested.is_set()
        ):
            # A stop reaches the run's worker and its children. A placed
            # worker keeps its task and client alive while those processes end.
            delivered = signal_worker(
                pid,
                signal.SIGTERM,
                reason="run-stop",
                run_dir=run_directory,
                run_id=run_directory.name,
                reach_run=True,
            )
            _record_ended(ended_pids, delivered)
            if (
                _run_uses_step(run_directory)
                and not (run_directory / "step-task.txt").exists()
            ):
                pending_step_since = (
                    now if pending_step_since is None else pending_step_since
                )
            if delivered:
                stop_deadline = now + stop_grace_seconds
                wait_started_at = now
        if stop_deadline is not None and now >= stop_deadline:
            # The worker outlived the stop grace. SIGKILL reaches the same
            # inner processes; the client is still waited on afterward.
            _record_ended(
                ended_pids,
                signal_worker(
                    pid,
                    signal.SIGKILL,
                    reason="worker-ignored-the-stop-grace-signal",
                    run_dir=run_directory,
                    run_id=run_directory.name,
                    reach_run=True,
                ),
            )
            stop_deadline = None
            stop_killed = True
        try:
            mtime_ns = manifest_path.stat().st_mtime_ns
        except OSError:
            mtime_ns = None
        if mtime_ns is not None and mtime_ns != seen_mtime_ns:
            seen_mtime_ns = mtime_ns
            written_at = now
            fresh = mtime_ns > baseline_ns
            is_done = fresh and bool(_worker_manifest_done_status(manifest_path))
            is_whole = is_done and _worker_manifest_is_whole(manifest_path)
            if is_done:
                if terminal_at is None:
                    terminal_at = now
            else:
                terminal_at = None
        # Delivered: a done manifest this attempt wrote, whole, and rested past
        # the quiet period. The grace is measured from the manifest's own write,
        # so a delivery noticed late still ends on schedule; the age is
        # subtracted unclamped, so once it reaches the grace the deadline is
        # already in the past and the worker is ended at once.
        settled = (
            mtime_ns is not None
            and is_done
            and is_whole
            and written_at is not None
            and now - written_at >= _WORKER_MANIFEST_QUIET_SECONDS
        )
        # A whole done manifest that will not rest cannot defer its signal past
        # the overall ceiling: the whole read the supervisor holds is the
        # delivery. An unwhole manifest never reaches this branch.
        ceiling_due = (
            mtime_ns is not None
            and is_done
            and is_whole
            and terminal_at is not None
            and now - terminal_at >= _WORKER_MANIFEST_CEILING_SECONDS
        )
        if settled or ceiling_due:
            age = time.time() - (mtime_ns / 1_000_000_000)
            deadline = now + grace_seconds - age
            if ceiling_due:
                deadline = min(deadline, terminal_at + grace_seconds)
        else:
            # Nothing whole, quiet and terminal is on disk: either the delivery
            # was withdrawn (the worker is working again, or has declared a wait
            # for resume) or a done manifest is still being written, so any
            # deadline an earlier read set is cleared and the worker is waited
            # on as before rather than ended on a withdrawn or half-written
            # delivery's clock.
            deadline = None
        if "deadline" in terminal_state:
            deadline = (
                min(deadline, terminal_state["deadline"])
                if deadline is not None
                else terminal_state["deadline"]
            )
        if (
            deadline is not None
            and signalled_at is None
            and (
                pending_step_resolution is None
                or (run_directory / "step-task.txt").exists()
            )
            and now >= deadline
        ):
            delivered = signal_worker(
                pid,
                signal.SIGTERM,
                reason=(
                    "worker-lingered-after-terminal-phase"
                    if terminal_state.get("phase")
                    else "worker-lingered-after-terminal-manifest"
                ),
                run_dir=run_directory,
                run_id=run_directory.name,
                reach_run=True,
            )
            _record_ended(ended_pids, delivered)
            if (
                _run_uses_step(run_directory)
                and not (run_directory / "step-task.txt").exists()
            ):
                pending_step_since = (
                    now if pending_step_since is None else pending_step_since
                )
            if delivered:
                signalled_at = now
                terminal_state["signalled_at"] = now
                terminal_state["forced_exit"] = {
                    "reason": "terminal-run",
                    "phase": terminal_state.get("phase")
                    or _worker_manifest_done_status(manifest_path),
                    "signalled_at": _utc_now(),
                }
                if wait_started_at is None:
                    wait_started_at = now
        elif (
            signalled_at is not None
            and now - signalled_at >= _WORKER_GRACE_KILL_SECONDS
        ):
            # The worker ignored the grace signal. SIGKILL cannot be ignored,
            # and the record names this second, harder signal.
            _record_ended(
                ended_pids,
                signal_worker(
                    pid,
                    signal.SIGKILL,
                    reason="worker-ignored-the-terminal-grace-signal",
                    run_dir=run_directory,
                    run_id=run_directory.name,
                    reach_run=True,
                ),
            )
            signalled_at = now
        if (run_directory / "step-task.txt").exists():
            pending_step_since = None
        elif (
            pending_step_since is not None
            and pending_step_resolution is None
            and now - pending_step_since >= _STEP_START_SETTLE_SECONDS
        ):
            # The scheduler can distinguish a pending request from a named
            # active step. An unreadable answer leaves the client untouched.
            pending_step_resolution = signal_pending_step_client(pid, run_directory)
            if pending_step_resolution is not None:
                if pending_step_resolution == "delivered":
                    _record_ended(ended_pids, [pid])
                if wait_started_at is None:
                    wait_started_at = now
        if (
            wait_started_at is not None
            and not long_wait_recorded
            and now - wait_started_at >= STEP_WAIT_CEILING_SECONDS
        ):
            _record_step_wait(run_directory, pid)
            long_wait_recorded = True
        time.sleep(_WORKER_MANIFEST_POLL_SECONDS)


# A supervisor's argv is not always the worker itself: some lanes start the
# worker through an intermediate, which exits while the worker runs on. The
# worker is then an orphan, and without this the kernel reparents it to init,
# where its exit cannot be collected and the attempt would be recorded as ended
# while its worker still works.
_PR_SET_CHILD_SUBREAPER = 36


def _become_child_subreaper() -> None:
    """Have the kernel reparent an orphaned worker to this supervisor.

    A worker is collectable only where its parent waits for it, and a launcher
    that exits ahead of its worker would otherwise hand the worker to init. As
    a child subreaper the supervisor receives it as its own child, so the wait
    for the worker and the exit record that ends the attempt both stay here.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        raise CrewError(
            f"prctl(PR_SET_CHILD_SUBREAPER) failed: {os.strerror(ctypes.get_errno())}"
        )


def _child_processes_of(pid: int) -> list[int]:
    """The pids the kernel currently parents to a process.

    Read from /proc rather than from a record, because a reparented worker is
    named nowhere: it was parented to a launcher that is gone by the time the
    wait for it begins. A child that already exited shows here too, as the
    zombie its parent has yet to reap.
    """
    children: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return children
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            stat = Path(f"/proc/{entry}/stat").read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            parent = int(stat[stat.rindex(")") + 2 :].split()[1])
        except (ValueError, IndexError):
            continue
        if parent == pid:
            children.append(int(entry))
    return sorted(children)


def _reap_the_launched_worker(
    pid: int,
    status: int | None,
    *,
    run_directory: Path,
    manifest_path: Path,
    grace_seconds: float,
    baseline_ns: int,
    stop_requested: threading.Event | None = None,
    stop_grace_seconds: float = 0.0,
    ended_pids: list[int] | None = None,
    terminal_state: dict[str, Any] | None = None,
) -> tuple[int, int | None]:
    """Collect the exit of the worker a launcher started and left behind.

    Returns the pid and wait status the attempt's exit record should name. When
    the immediate child was the worker they are unchanged. When it was an
    intermediate that exited first, the worker it started was reparented to
    this supervisor as a child subreaper, and it is waited on exactly as a
    directly spawned worker is — under the same terminal-manifest grace and the
    same stop bound — so the record names the exit that ended the attempt's
    worker rather than a launcher's exit taken while the worker still runs.
    """
    worker_pid, worker_status = pid, status
    signalled = status is not None and os.WIFSIGNALED(status)
    if signalled and not ended_pids:
        # A launcher hands the attempt to its worker by exiting; it is not
        # killed. A spawned child that ended by signal ended the attempt's own
        # worker. A terminal attempt still owes cleanup of those descendants;
        # a working attempt keeps its exit available for recovery immediately.
        phase = _terminal_attempt_phase(run_directory, terminal_state or {})
        try:
            delivered = (
                manifest_path.stat().st_mtime_ns > baseline_ns
                and _worker_manifest_done_status(manifest_path)
                and _worker_manifest_is_whole(manifest_path)
            )
        except OSError:
            delivered = False
        if not phase and not delivered:
            return worker_pid, worker_status
    while True:
        children = _child_processes_of(os.getpid())
        if not children:
            return worker_pid, worker_status
        for child in children:
            child_status = _reap_worker_on_its_terminal_manifest(
                child,
                run_directory=run_directory,
                manifest_path=manifest_path,
                grace_seconds=grace_seconds,
                baseline_ns=baseline_ns,
                stop_requested=stop_requested,
                stop_grace_seconds=stop_grace_seconds,
                ended_pids=ended_pids,
                terminal_state=terminal_state,
            )
            if child_status is not None and not signalled:
                # The exit that ended the wait is the attempt's exit; a child
                # reaped elsewhere leaves the one already held standing. An
                # externally signalled harness keeps its own exit identity
                # while its leftover descendants are collected.
                worker_pid, worker_status = child, child_status


def _run_supervisor(spec_path: Path) -> int:
    """Take the snapshot, launch the worker, collect its exit, and stop.

    The supervisor holds the worker's parentage for the whole run, so it is the
    only process that can collect the exit a reparented worker would otherwise
    hand to init. A stop is recorded rather than ignored or acted on directly:
    the supervisor survives one so it can write the exit a post-spawn stop
    caused, and it abandons the launch when the stop arrived before the worker
    existed.

    This process outlives the launch that started it, and the launcher does not:
    a CLI dispatch records its reservation and returns about two seconds later,
    so a beat only the launcher renewed would lapse while this supervisor and
    its worker were still working. The beat is published here, from the process
    that stays for the whole run, so a holder's host reads as live for as long
    as the run lives rather than for as long as its launcher.
    """
    _publish_reservation_host()
    try:
        spec = json.loads(spec_path.read_text())
    except (OSError, ValueError):
        return 0
    if not isinstance(spec, Mapping):
        return 0
    run_directory = Path(str(spec.get("run_directory") or ""))
    run_id = str(spec.get("run_id") or "")
    try:
        attempt = int(spec.get("attempt") or 1)
    except (TypeError, ValueError):
        attempt = 1
    stop_requested = _record_stop_before_spawn()
    _supervisor_tree_snapshot(spec)
    launched_at = _utc_now()
    # The spawner writes the worker record as the worker starts, before the
    # startup watch can hold the launch, so it takes this attempt's launch time
    # from the spec rather than recomputing one after the watch has returned.
    spec["launched_at"] = launched_at
    if stop_requested.is_set():
        # The stop arrived while the snapshot ran, before any worker existed,
        # so none is spawned and the launch is over before it began.
        _record_launch_abandoned_before_spawn(
            spec, run_directory, attempt=attempt, launched_at=launched_at
        )
        return 0
    # SIGTERM and SIGHUP stay blocked across the stop read and the spawn, so a
    # stop delivered between them is deferred rather than running its handler
    # and being missed. It is read again here, immediately before the spawn: a
    # stop delivered inside this window means no worker is ever spawned.
    blocked = {signal.SIGTERM, signal.SIGHUP}
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
    try:
        if _stop_is_requested(stop_requested, blocked):
            _record_launch_abandoned_before_spawn(
                spec, run_directory, attempt=attempt, launched_at=launched_at
            )
            return 0
        try:
            # Before the worker exists, so an intermediate that exits ahead of
            # the worker it starts leaves that worker parented here rather than
            # to init, where its exit would be uncollectable.
            _become_child_subreaper()
            pid = _supervisor_spawn_worker(spec)
        except _SupersededSupervisorError as exc:
            # This supervisor owns no current records. A launch-failure receipt
            # here would overwrite the replacement attempt's canonical exit.
            print(str(exc), file=sys.stderr, flush=True)
            return 0
        except (OSError, ValueError, KeyError, CrewError) as exc:
            evidence = _launch_failure_evidence(
                str(spec.get("run_id") or ""), run_directory
            )
            recorded = exc.__cause__ if isinstance(exc, _PointerMissingError) else exc
            failure_record = _supervisor_exit_record(
                run_id=str(spec.get("run_id") or ""),
                attempt=attempt,
                worker_pid=None,
                launched_at=launched_at,
                status=None,
                run_directory=run_directory,
            ) | {
                "detail": _launch_failure_detail(exc, spec),
                "launch_failure": {
                    "kind": (
                        "pointer-missing"
                        if isinstance(exc, _PointerMissingError)
                        else "spawn"
                    ),
                    "exception_type": type(recorded).__name__,
                    "message": str(recorded),
                    **evidence,
                },
            }
            _write_attempt_artifact(
                run_directory,
                EXIT_RECORD_NAME,
                failure_record,
                attempt=attempt,
            )
            _publish_stored_phase(spec, ended=True, exit_record=failure_record)
            return 0
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
    registered_at = _claim_registration_for_worker(run_directory, run_id)
    _write_attempt_artifact(
        run_directory,
        WORKER_RECORD_NAME,
        _worker_record_payload(
            spec,
            pid=pid,
            attempt=attempt,
            launched_at=launched_at,
            registered_at=registered_at,
        ),
        attempt=attempt,
    )
    if attempt == 1 and registered_at:
        try:
            _remember_claim_launch_interval(run_id, registered_at, launched_at)
        except (OSError, ValueError, TypeError) as exc:
            print(f"claim grace observation unavailable: {exc}", file=sys.stderr)
    _publish_stored_phase(spec, ended=False)
    # The spawn retry's startup poll reaps a worker that exits inside its
    # window, and the pid it hands back then carries that exit: waiting on the
    # pid would get ECHILD and the record would name neither a code nor a
    # signal, so the carried exit is the attempt's exit. A worker that outlived
    # the poll carries none and is supervised exactly as before.
    status = getattr(pid, "collected_wait_status", None)
    ended: list[int] = []
    terminal_state: dict[str, Any] = {"attempt": attempt}
    if status is None:
        status = _reap_worker_on_its_terminal_manifest(
            pid,
            run_directory=run_directory,
            manifest_path=_supervisor_manifest_path(run_id),
            grace_seconds=_terminal_manifest_grace_seconds(),
            baseline_ns=_supervisor_manifest_baseline_ns(
                run_id, spec, supervisor_started_at=launched_at
            ),
            stop_requested=stop_requested,
            stop_grace_seconds=_stop_grace_seconds(),
            ended_pids=ended,
            terminal_state=terminal_state,
        )
    worker_pid, status = _reap_the_launched_worker(
        pid,
        status,
        run_directory=run_directory,
        manifest_path=_supervisor_manifest_path(run_id),
        grace_seconds=_terminal_manifest_grace_seconds(),
        baseline_ns=_supervisor_manifest_baseline_ns(
            run_id, spec, supervisor_started_at=launched_at
        ),
        stop_requested=stop_requested,
        stop_grace_seconds=_stop_grace_seconds(),
        ended_pids=ended,
        terminal_state=terminal_state,
    )
    exit_record = _supervisor_exit_record(
        run_id=str(spec.get("run_id") or ""),
        attempt=attempt,
        worker_pid=worker_pid,
        launched_at=launched_at,
        status=status,
        run_directory=run_directory,
        ended_pids=ended,
        forced_exit=terminal_state.get("forced_exit"),
    )
    _write_attempt_artifact(
        run_directory,
        EXIT_RECORD_NAME,
        exit_record,
        attempt=attempt,
    )
    filed = _file_delivered_review_records(run_id, run_directory, attempt=attempt)
    if filed:
        _write_attempt_artifact(
            run_directory,
            REVIEW_FILED_RECORD_NAME,
            {"run_id": run_id, "attempt": attempt, "filed": filed},
            attempt=attempt,
        )
    _publish_stored_phase(spec, ended=True, exit_record=exit_record)
    return 0


def _file_delivered_review_records(
    run_id: str, run_directory: Path, *, attempt: int
) -> list[str]:
    """File a review's delivered records into the store as its worker ends.

    The supervisor runs outside the fence, so it holds no grant the worker had
    to widen to reach the store, and the store's own writer places each record
    exactly where every store reader already looks for it. The filing is
    recorded beside the exit record rather than only performed, because a run
    whose record reached the store and one whose record never parsed read the
    same from the store alone. A run that delivers nothing files nothing, so a
    non-review run pays one pointer read and no store write.
    """
    from reckon.crew import recovery_review_delivery as delivery
    from reckon.crew import runs as runs_module

    try:
        record = runs_module.read_pointer(run_id)
        written = delivery.file_review_records_into_store(record)
    except (CrewError, OSError, ValueError, TypeError) as exc:
        print(
            f"review filing unavailable: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return []
    return [str(path) for path in written]


def _claim_registration_for_worker(run_directory: Path, run_id: str) -> str:
    """Read this run's registration instant for its worker receipt."""
    return str(read_claim(run_directory, run_id).get("claim_registered_at") or "")


def _remember_claim_launch_interval(
    run_id: str, registered_at: str, launched_at: str
) -> None:
    """Keep a bounded, process independent index of durable worker receipts."""
    registered = parse_utc(registered_at)
    launched = parse_utc(launched_at)
    if registered is None or launched is None:
        return
    seconds = (launched - registered).total_seconds()
    if seconds < 0:
        return
    path = crew_home() / CLAIM_GRACE_OBSERVATIONS_NAME
    with _pointer_lock("claim-grace-observations"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = {}
        rows = payload.get("intervals") if isinstance(payload, Mapping) else None
        observations = (
            [
                row
                for row in rows
                if isinstance(row, Mapping) and row.get("run_id") != run_id
            ]
            if isinstance(rows, list)
            else []
        )
        observations.append({"run_id": run_id, "seconds": seconds})
        observations.sort(key=lambda row: str(row.get("run_id") or ""))
        _write_json(path, {"intervals": observations[-CLAIM_GRACE_OBSERVATION_LIMIT:]})


from .dispatch_admission import (  # noqa: E402
    _require_fleet_gate_open,
)

from .dispatch_picker import (  # noqa: E402
    _write_existing_pointer,
)

from .dispatch_sessions import (  # noqa: E402
    _harness_behind_the_fence,
    _recorded_manifest_path,
)

from .dispatch_watch import (  # noqa: E402
    _open_request_fifo,
)
