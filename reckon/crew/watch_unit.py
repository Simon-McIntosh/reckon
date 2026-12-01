# ruff: noqa: I001
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import signal
import shlex
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from reckon._store import (
    _config_home,
    write_json_atomically,
)
from reckon.crew.host_lease import HostLease, LeaseHolder
from reckon.crew.node import (
    DEFAULT_WATCH_STALL_WINDOW,
    CrewError,
    parse_duration,
)
from reckon.node_exclusive_lock import exclusive_lock


def _producer_identity(record: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(record.get(key) for key in ("host", "pid", "pid_start_time"))


def record_producer_start(project: str, watcher: dict[str, Any]) -> None:
    """Link a replacement's acquisition to the preceding producer's exit."""
    from reckon.crew import runs

    watcher["started_at_epoch"] = time.time()
    watcher["last_stage"] = "registered"
    if not watcher.get("pid"):
        return
    with exclusive_lock(runs.watch_registration_lock_path(project)):
        record = runs.read_watch_registration(project)
        if _producer_identity(record) != _producer_identity(watcher):
            return
        previous = record.get("exit_record")
        if isinstance(previous, dict) and _producer_identity(
            previous
        ) != _producer_identity(watcher):
            record["restart_record"] = {
                "pid": watcher["pid"],
                "pid_start_time": watcher.get("pid_start_time"),
                "host": watcher.get("host"),
                "parent_pid": watcher.get("parent_pid"),
                "restarted_at": watcher["started_at_epoch"],
                "previous_exit": previous,
            }
        record.update(exit_record=None, last_stage=watcher["last_stage"])
        write_json_atomically(runs.watch_registration_path(project), record)


def record_producer_exit(
    project: str, watcher: Mapping[str, Any], error: BaseException | None = None
) -> None:
    """Persist the outcome while the producer still owns its seat.

    Compare the process identity under the registration's shared lock: a
    producer superseded through a replaced seat must not amend its successor.
    The receipt is separate from the seat inode so releasing that inode leaves
    the last outcome readable, and a replacement can carry it into its receipt.
    """
    from reckon.crew import runs

    if not watcher.get("pid"):
        return
    status = 0
    reason = "watch stream ended"
    if isinstance(error, SystemExit):
        status = (
            error.code if isinstance(error.code, int) else int(error.code is not None)
        )
    elif isinstance(error, KeyboardInterrupt):
        status = 128 + signal.SIGINT
    elif error is not None and not isinstance(error, GeneratorExit):
        status = 1
    if error is not None:
        reason = type(error).__name__ + (f": {error}" if str(error) else "")
    with exclusive_lock(runs.watch_registration_lock_path(project)):
        record = runs.read_watch_registration(project)
        if _producer_identity(record) != _producer_identity(watcher):
            return
        previous = record.get("exit_record")
        if isinstance(previous, dict) and _producer_identity(
            previous
        ) == _producer_identity(watcher):
            return
        lease_lapsed_at = None
        remaining = runs.watch_lease_remaining_from_record(record)
        if remaining is not None and remaining <= 0:
            lease_lapsed_at = record["lease_renewed_at"] + runs.producer_lease_seconds()
            if error is None or status == runs.WATCH_SEAT_LOST_EXIT:
                reason = "producer lease expired"
        record["exit_record"] = {
            **{key: watcher.get(key) for key in ("host", "pid", "pid_start_time")},
            "exit_status": status,
            "last_stage": watcher.get("last_stage", "registered"),
            "reason": reason,
            "started_at_epoch": watcher.get("started_at_epoch"),
            "exited_at": time.time(),
            "lease_lapsed_at": lease_lapsed_at,
        }
        write_json_atomically(runs.watch_registration_path(project), record)


# The sibling suffix that carries one project's last failed producer start.
# It sits beside the watch log rather than in the seat record because the
# producer that fails at start never takes the seat, so a fact kept only there
# would be absent in exactly the case it is needed for.
PRODUCER_START_FAILURE_SUFFIX = ".start-failure.json"


def watch_start_failure_path(project: str) -> Path:
    """The file holding the last failed producer start's own words."""
    log = watch_log_path(project)
    return log.with_name(log.name.removesuffix(".log") + PRODUCER_START_FAILURE_SUFFIX)


def read_producer_start_failure(project: str) -> dict[str, Any] | None:
    """The last recorded failed start for one project, or None when none stands.

    Unreadable is the same answer as absent: a record this reader cannot decode
    says nothing about a producer, and a reader that raised instead would make a
    damaged file stop every launch for the project.
    """
    try:
        value = json.loads(
            watch_start_failure_path(project).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or not value.get("message"):
        return None
    failed_at = value.get("failed_at")
    if isinstance(failed_at, bool) or not isinstance(failed_at, (int, float)):
        return None
    return value


def record_producer_start_failure(
    project: str,
    *,
    pid: int | None,
    status: int | None,
    message: str,
    attempts: int,
    giving_up: bool,
) -> dict[str, Any]:
    """Record why a project's producer could not start, and drop its claim.

    The record is written from the supervising wrapper, which is the only
    process that sees the producer's own words before it exits, and it is read
    by the obligations derivation and by the arming path. The registration is
    cleared in the same call: a producer that has exited must not keep naming a
    pid, and the lease instant is left where it stood rather than advanced,
    because nothing renewed it.

    A registration naming a different producer is left alone: a successor that
    took the seat between the failure and this write owns the record, and this
    call would otherwise erase a live claim.
    """
    failure = {
        "project": project,
        "failed_at": time.time(),
        "pid": pid,
        "exit_status": status,
        "message": message,
        "attempts": attempts,
        "giving_up": bool(giving_up),
        "log_path": str(watch_log_path(project)),
    }
    path = watch_start_failure_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomically(path, failure)
    _forget_exited_producer(project, pid)
    return failure


def _forget_exited_producer(project: str, pid: int | None) -> None:
    """Drop a registration's claim once the producer it names has exited."""
    from reckon.crew import runs

    if pid is None:
        return
    with exclusive_lock(runs.watch_registration_lock_path(project)):
        record = runs.read_watch_registration(project)
        if not record or str(record.get("pid")) != str(pid):
            return
        for key in ("pid", "pid_start_time", "host", "started_at"):
            record.pop(key, None)
        record["producer_start_failed_at"] = time.time()
        write_json_atomically(runs.watch_registration_path(project), record)


def _current_producer_start_failure(
    project: str, *, watcher_live: bool
) -> dict[str, Any] | None:
    """The start failure that still stands for a project, if one does.

    A failure stops standing when a producer is live, or when a later seat was
    taken: the producer writes its lease renewal at the instant it takes the
    seat, so a renewal newer than the failure is a producer that started after
    it and the record is history rather than news.
    """
    failure = read_producer_start_failure(project)
    if failure is None or watcher_live:
        return None
    from reckon.crew import runs

    try:
        lease = runs.watch_lease_renewed_at(project)
    except (OSError, ValueError):
        lease = None
    if lease is not None and float(lease) > float(failure["failed_at"]):
        return None
    return failure


def producer_start_failure(project: str) -> dict[str, Any] | None:
    """The failed producer start a project stands behind now, or None."""
    return watch_state(project).get("producer_start_failure")


def watch_host_lease(project: str):
    """The shared-storage lease for a project's producer seat."""
    path = watch_lock_path(project)
    return HostLease(
        path.parent,
        path.stem,
        socket.gethostname(),
        os.getpid(),
        os.environ.get("SLURM_JOB_ID", ""),
    )


@dataclass(frozen=True)
class WatchHolder:
    """A seat lease as a read sees it: its live holder, and one left stale.

    A holder confirmed dead by this host is reported in ``stale`` and left on
    disk. Whether a caller may clear it depends on who the caller is: a read
    answers a question about the fleet and must not decide ownership from a
    process-table probe, while a producer taking the seat clears it on its way
    through. Reporting the two answers separately is what lets the read path
    stay write-free without the stale holder disappearing from the record.
    """

    live: LeaseHolder | None
    stale: LeaseHolder | None


def _fresh_watch_holder(project: str, record: Mapping[str, Any]) -> WatchHolder:
    """Read the seat lease, separating a live holder from one confirmed dead."""
    lease = watch_host_lease(project)
    holder = lease.holder()
    if holder is None or holder.host != socket.gethostname():
        return WatchHolder(live=holder, stale=None)
    if (record.get("host"), record.get("pid")) == (holder.host, holder.pid):
        dead = record_process_alive(record) is False
    else:
        dead = process_alive(holder.pid) is False
    if dead:
        return WatchHolder(live=None, stale=holder)
    return WatchHolder(live=holder, stale=None)


def _seat_host(record: Mapping[str, Any]) -> str:
    """The host a seat record names as its producer's, or an empty string."""
    return str(record.get("host") or "")


def _seat_names_a_foreign_host(record: Mapping[str, Any]) -> bool:
    """Report whether a seat record names a host that is not this one.

    Distinct from :func:`_seat_host_is_local` because a record naming *no* host
    is neither: it predates the field, or it is an erased seat, and both are read
    differently from a seat known to belong elsewhere.
    """
    host = _seat_host(record)
    return bool(host) and host != socket.gethostname()


def _seat_stream_fresh(project: str, record: Mapping[str, Any]) -> bool:
    """Report whether a seat's transition stream moved within its stall window.

    The stream lies on the same shared home as the seat, so a line written to it
    recently is the one piece of evidence a reader on another host has that a
    producer it cannot see is still producing. An empty seat record names no
    window, so the default one is used.
    """
    window = record.get("stall_window") or DEFAULT_WATCH_STALL_WINDOW
    try:
        seconds = parse_duration(str(window))
    except (CrewError, TypeError, ValueError):
        seconds = parse_duration(DEFAULT_WATCH_STALL_WINDOW)
    try:
        written = watch_stream_path(project).stat().st_mtime
    except OSError:
        return False
    return (time.time() - written) <= seconds


def _record_producer_running(
    record: Mapping[str, Any], *, project: str | None = None
) -> bool:
    """Report whether a seat record names a producer that is live now.

    Drawn from the process table, not from the seat's held-state: a live
    producer whose record no longer holds the seat lock still reads as live,
    which is the direction a guard must not be fooled in. Deliberately not the
    start-time gate :func:`producer_live` applies — a running process is live
    whether or not its recorded start time still matches, because the
    start-time check exists for who may *signal* that process, a different
    question than whether it is running.

    The process table answers only for a record this host issued. A record
    naming another host is judged by its transition stream instead, which is the
    one piece of evidence that crosses the shared home. A record naming no host
    at all is an erased seat or a legacy one and is read against the local table,
    exactly as it always was: admission is a question about a producer, and a
    record that names no producer to admit answers nothing.

    ``project`` names the stream for a record that carries no project of its own.
    """
    if project:
        lease = watch_host_lease(project)
        holder = lease.holder()
        if holder is not None and holder.host != socket.gethostname():
            return True
        if (
            holder is None
            and lease.path.exists()
            and _seat_names_a_foreign_host(record)
        ):
            return False
    if _seat_names_a_foreign_host(record):
        return _stream_says_alive(record, project)
    pid = record.get("pid")
    return bool(pid) and record_process_alive(record, match_start_time=False) is True


def _seat_project(record: Mapping[str, Any], project: str | None) -> str:
    """The project whose stream a seat record is judged against."""
    if project:
        return str(project)
    return str(record.get("project") or "")


def _stream_says_alive(record: Mapping[str, Any], project: str | None) -> bool:
    """Whether a seat's stream is moving, for a record that carries no project."""
    name = _seat_project(record, project)
    return bool(name) and _seat_stream_fresh(name, record)


def live_foreign_seat_host(project: str) -> str:
    """The host a live foreign seat names, or an empty string when none."""
    return live_foreign_seat(project)[0]


def live_foreign_seat(project: str) -> tuple[str, str]:
    """Read a live foreign seat's host and code stamp from one seat record.

    The seated producer renews its host lease even when no transition occurs.
    A moving stream remains a second witness when the lease is absent. A lease
    held on a different host cannot validate this seat's code stamp or host.
    """
    try:
        with watch_lock_path(project).open("rb") as handle:
            record = _read_watch_record(handle)
    except OSError:
        return "", ""
    if not _seat_names_a_foreign_host(record):
        return "", ""
    host = _seat_host(record)
    holder = watch_host_lease(project).holder()
    if (holder is not None and holder.host == host) or _seat_stream_fresh(
        project, record
    ):
        return host, str(record.get("code_stamp") or "")
    return "", ""


def seat_names_a_live_foreign_producer(project: str) -> bool:
    """Report whether a project's seat names a foreign host still producing.

    A test on :func:`live_foreign_seat_host`'s result, so a caller that needs
    only the yes/no and a caller that needs the host read one judgement.
    """
    return bool(live_foreign_seat_host(project))


# ── Producer start-up decision ──────────────────────────────────────────────


def _hosts_match(host: str, node: str) -> bool:
    """Whether a producer host and a fleet-record node name one machine.

    A fleet record publishes a short hostname, while a seat records
    ``socket.gethostname()`` whole, so both are compared on the short form. An
    empty name matches nothing: a record that names no node says nothing about
    where this producer runs, and an absent fleet record must never read as a
    foreign host.
    """
    from reckon.crew.fleet_supervisor import _short_hostname

    left = _short_hostname(str(host or ""))
    right = _short_hostname(str(node or ""))
    return bool(left) and bool(right) and left == right


def _fleet_node_from_record(record: Mapping[str, Any] | None) -> str:
    """The node a fleet record names, or an empty string when it names none."""
    if not record:
        return ""
    return str(record.get("node") or "")


def fleet_record_node() -> str:
    """The node the published fleet record names, or "" when none is readable.

    Read through the fleet record's existing owner rather than a new path
    literal: ``dispatch_launch`` already resolves the record from
    ``RECKON_FLEET_RECORD`` and ``XDG_STATE_HOME``, and a second resolution
    would drift from the one the spawn path acts on.
    """
    from reckon.crew.dispatch_launch import _read_fleet_record

    return _fleet_node_from_record(_read_fleet_record())


def runs_launched_on(project: str, node: str) -> list[str]:
    """Run ids of a project's live runs whose ``launcher_host`` is ``node``.

    A pointer's ``launcher_host`` names the machine that issued its worker pid.
    For a producer on another host that is the run whose liveness it cannot
    probe: the number answers only on the machine that issued it.
    """
    if not node:
        return []
    from reckon.crew.runs import _list_live_records

    # The pointers are read, not listed through ``list_live``: that one
    # publishes the watcher stream and can start an obligations sweep, and this
    # question is asked on every lease renewal — a misplaced producer would
    # scan and publish the fleet every renewal to answer it.
    return [
        str(record.get("run_id") or "")
        for record in _list_live_records(project=project)
        if _hosts_match(str(record.get("launcher_host") or ""), node)
    ]


def _unit_disable_command(unit: str) -> list[str]:
    """The command that stops ``unit`` and keeps its policy from reviving it.

    Composed, never run here: the caller carries it onto the announcement so the
    seat is given up without the producer subcommand reaching into the service
    manager itself. It is the same ``systemctl --user`` surface the arming path
    drives.
    """
    return ["systemctl", "--user", "disable", "--now", unit]


def producer_start_decision(
    project: str,
    *,
    host: str | None = None,
    fleet_record: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Decide whether a producer must release its seat and exit.

    A producer whose host is not the node the fleet record names cannot probe a
    worker pid issued on that node, so every liveness reading it publishes for a
    run launched there reads unknown while it still holds the seat that would
    let a producer on the fleet node start. When this project has a live run
    launched on that node, the two facts together make this producer misplaced:
    the verdict is to release the seat and exit, disabling the unit first so
    ``Restart=always`` cannot bring the same misplaced producer back every few
    seconds.

    The fleet record is read through its existing owner, and the decision is
    made here beside the readers that already judge a foreign seat, so the
    producer's own verdict cannot disagree with what those readers report.

    The same host, an absent fleet record, and a project with no run launched on
    the fleet node all hold: a producer that holds is the one already at work,
    and nothing in those cases says it is somewhere it cannot serve.
    """
    resolved_host = host or socket.gethostname()
    node = (
        _fleet_node_from_record(fleet_record)
        if fleet_record is not None
        else fleet_record_node()
    )
    base = {
        "project": project,
        "host": resolved_host,
        "fleet_node": node,
        "runs": [],
        "unit": None,
        "unit_disable_command": None,
        "announcement": None,
    }
    if not node:
        return {**base, "action": "hold", "reason": "no fleet record names a node"}
    if _hosts_match(resolved_host, node):
        return {
            **base,
            "action": "hold",
            "reason": f"producer host is the fleet record's node {node!r}",
        }
    runs = runs_launched_on(project, node)
    if not runs:
        return {
            **base,
            "action": "hold",
            "reason": f"no live run of {project!r} was launched on {node!r}",
        }
    unit = str(
        (environ if environ is not None else os.environ).get(WATCH_UNIT_ENV) or ""
    )
    return {
        **base,
        "action": "release-and-exit",
        "reason": (
            f"producer on {resolved_host!r} holds the seat while runs were "
            f"launched on the fleet record's node {node!r}"
        ),
        "runs": runs,
        "unit": unit or None,
        "unit_disable_command": _unit_disable_command(unit) if unit else None,
        "announcement": (
            f"reckon crew watch releasing the seat: producer on "
            f"{resolved_host} cannot probe runs launched on the fleet node "
            f"{node}; exiting"
        ),
    }


# The unit-disable command and the process exit are seams rather than direct
# calls: a test drives the producer's decision without the service manager that
# would stop the test's own session, and records the command instead of running
# it. Production resolves both to the real thing.
_UNIT_DISABLE_RUNNER: Callable[[list[str]], Any] = subprocess.run
_EXIT_PROCESS: Callable[[int], None] = sys.exit

# The projects whose release this process has already announced. A producer is
# asked the question at start-up and again on every renewal, and the answer is
# news on the first asking only.
_ANNOUNCED_RELEASES: set[str] = set()


def release_watch_seat(project: str) -> bool:
    """Give up the producer seat this process holds, and its registration.

    Returns whether anything was held here to release. The record is erased
    through the held handle before the lock is dropped, and the host lease is
    given back, so a producer on the fleet node reads a free seat rather than a
    foreign one whose transition stream was just written to — freshness is
    otherwise the evidence that keeps it waiting. The descriptor is left open
    and only unlocked: the claim that opened it closes it on the way out, and
    closing it here would make that teardown fail on a descriptor already gone.
    """
    from reckon.crew import runs

    handle = runs._WATCH_SEAT_HANDLES.get(project)
    lease = runs._WATCH_HOST_LEASES.get(project)
    released = handle is not None or lease is not None
    if handle is not None:
        watcher = _read_watch_record(handle)
        record_producer_exit(
            project, {**watcher, "last_stage": "placement-check"}, SystemExit(0)
        )
    with contextlib.suppress(OSError, ValueError):
        if handle is not None:
            _write_watch_record(handle, {})
    with contextlib.suppress(OSError, ValueError):
        runs.drop_watch_seat(project, handle)
    if lease is not None:
        lease.release()
    return released


def seat_moved_row(project: str, verdict: Mapping[str, Any]) -> dict[str, Any]:
    """One watch row announcing that a producer's seat moved between hosts.

    A seat changing hands is a state change a coordinator oversees, so the
    release is written to the project's watch stream rather than only to the
    producer's own log. The row names both hosts — the one giving the seat up
    and the fleet node taking it — as structured fields beside the free-text
    clause a person reads, so a reader needs no parsing to know where the work
    moved. ``to_state`` selects the pane's ``seat moved`` word; no run's state
    changes when a seat moves, which is why the row carries that word rather
    than any producer state.
    """
    from reckon.crew import recovery_watch
    from reckon.crew.ticker import SEAT_MOVED_STATE

    from_host = str(verdict.get("host") or "")
    to_host = str(verdict.get("fleet_node") or "")
    row = recovery_watch._watch_transition(
        project,
        kind="transition",
        snapshot={
            "run_id": None,
            "node": to_host,
            "session": "",
            "role": "",
            "backend": "",
            "model": "",
            "detail": (
                f"seat released on {from_host}, which cannot probe runs "
                f"launched on the fleet node; the producer on {to_host} takes it"
            ),
            "recovery_classification": SEAT_MOVED_STATE,
        },
        previous=None,
        current=SEAT_MOVED_STATE,
        counts={"working": 0, "blocked": 0, "unpromoted": 0},
        spend_runs=[],
    )
    row["seat_from_host"] = from_host
    row["seat_to_host"] = to_host
    return row


def announce_seat_moved(project: str, verdict: Mapping[str, Any]) -> None:
    """Append the seat-moved row to the project's watch stream.

    A stream that cannot be written is not fatal: the release itself has
    already happened and ends the process either way, so a failure here costs
    the announcement rather than the release.
    """
    from reckon.crew import runs

    try:
        row = seat_moved_row(project, verdict)
        runs._append_watch_lines(watch_stream_path(project), [row])
    except Exception:  # noqa: BLE001 - a row that cannot be written never blocks the release
        return


#: The event name a submission row carries. Its own kind, so a reader never
#: mistakes a session being told its request started for a run's state change:
#: the run's states come from the producer's fold, and this row is the admit
#: pass speaking about the request it just submitted.
SUBMISSION_EVENT = "submission"


def submission_row(
    pointer: Mapping[str, Any],
    launched: Mapping[str, Any],
    *,
    advice: str = "",
) -> dict[str, Any]:
    """One watch row telling a session its queued request was submitted.

    A coordinator queues many sections in one beat and the admit service
    submits them as slots free, so the moment a request starts is news the
    coordinator cannot see from the dispatch it made hours earlier. The row
    names the run, the plan section, the lane and model it started on, the
    advice it carried and the ``crew tell`` command that reaches the worker, so
    the steering the coordinator has learned since queueing can be sent at
    once rather than waiting for the next tick to announce the start.

    The row is addressed to the request's own session, so a pane scoped to
    another session never reads it. It states facts only: the sentence a person
    reads is composed from them by whoever renders the row.
    """
    node = pointer.get("node")
    node = node if isinstance(node, Mapping) else {}
    launched_node = launched.get("node")
    launched_node = launched_node if isinstance(launched_node, Mapping) else {}
    agent = launched.get("agent")
    agent = agent if isinstance(agent, Mapping) else {}
    run_id = str(launched.get("run_id") or pointer.get("run_id") or "")
    project = str(pointer.get("project") or launched.get("project") or "")
    session = str(pointer.get("session") or launched.get("session") or "")
    plan = str(node.get("plan") or launched_node.get("plan") or "")
    section = str(node.get("section") or launched_node.get("section") or "")
    lane = str(launched.get("lane") or pointer.get("backend") or "")
    model = str(agent.get("model") or launched.get("model_key") or "")
    effort = str(agent.get("effort") or "")
    tell_command = f"reckon crew tell --run {run_id} '<message>'"
    return {
        "project": project,
        "event": SUBMISSION_EVENT,
        "kind": SUBMISSION_EVENT,
        "observed_at": _utc_now(),
        "run_id": run_id,
        "node": str(node.get("id") or launched_node.get("id") or ""),
        "session": session,
        "plan": plan,
        "section": section,
        "lane": lane,
        "model": model,
        "effort": effort,
        "advice": str(advice),
        "tell_command": tell_command,
        "detail": (
            f"queued request submitted: run {run_id} "
            f"({plan} §{section}) on lane {lane} model {model}; "
            f"steer it with {tell_command}"
        ),
    }


def announce_submission(
    pointer: Mapping[str, Any],
    launched: Mapping[str, Any],
    *,
    advice: str = "",
) -> None:
    """Append the submission row to the project's watch stream.

    The launch has already happened by the time this is called, so a stream
    that cannot be written costs the announcement rather than the launch. A
    request whose pointer names no session has no reader to address, so it
    writes no row; the launch itself is unaffected.
    """
    from reckon.crew import runs

    try:
        row = submission_row(pointer, launched, advice=advice)
        if not row["project"] or not row["run_id"] or not row["session"]:
            return
        runs._append_watch_lines(watch_stream_path(row["project"]), [row])
    except Exception:  # noqa: BLE001 - a row that cannot be written never blocks a launch
        return


def release_seat_when_misplaced(
    project: str,
    *,
    host: str | None = None,
    environ: Mapping[str, str] | None = None,
    runner: Callable[[list[str]], Any] | None = None,
    exit_process: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Take the producer's own verdict on its seat, and act on a release.

    A hold is returned to the caller, which stays at work. A release-and-exit
    first disables the unit that would restart this producer, so a restart
    policy cannot bring the same misplaced producer back, then gives up the
    seat, writes one row to the project's watch stream so the panes draw the
    seat moving, announces the release once naming both hosts, and ends the
    process.

    Called at start-up and on every lease renewal: a producer can be reloaded
    onto another host after it has taken the seat, so the start-up answer alone
    would leave that one holding a seat it cannot serve.
    """
    verdict = producer_start_decision(project, host=host, environ=environ)
    if verdict["action"] != "release-and-exit":
        return verdict
    command = verdict["unit_disable_command"]
    if command:
        (runner if runner is not None else _UNIT_DISABLE_RUNNER)(command)
    release_watch_seat(project)
    if project not in _ANNOUNCED_RELEASES:
        _ANNOUNCED_RELEASES.add(project)
        announce_seat_moved(project, verdict)
        print(verdict["announcement"], flush=True)
    (exit_process if exit_process is not None else _EXIT_PROCESS)(0)
    return verdict


def watch_state(project: str, *, session: str | None = None) -> dict[str, Any]:
    """Return the paste-ready arming line and process-backed watcher liveness."""
    arming_line = _watch_arming_line(project)
    attach_line = _watch_attach_line(project, session=session)
    path = watch_lock_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Delivery is reported beside the seat because reading one without the
    # other is how "a watcher is live" came to mean "I will be told".
    delivery = follower_state(project, session) if session is not None else None
    attached = None if delivery is None else bool(delivery["live"])
    with path.open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            registration = _read_watch_record(handle)
        else:
            registration = _read_watch_record(handle)
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    # Liveness is reconciled against the process table rather than read from
    # the seat's held-state: a probe that sees the lock free reads a running
    # producer as absent, and one that sees it held reads a dead process as
    # live — each the wrong way to decide a dispatch guard. The running answer
    # is the one the guard may trust.
    holder = _fresh_watch_holder(project, registration).live
    if holder is not None:
        if (registration.get("host"), registration.get("pid")) != (
            holder.host,
            holder.pid,
        ):
            registration = {"project": project}
        registration.update(host=holder.host, pid=holder.pid, job=holder.job)
    watcher_live = _record_producer_running(registration, project=project)
    start_failure = _current_producer_start_failure(project, watcher_live=watcher_live)
    return {
        "arming_line": arming_line,
        "attach_line": attach_line,
        "ensure_line": watcher_ensure_line(project),
        "unit": registration.get("unit"),
        "watcher_live": watcher_live,
        # Whether a producer is armed for the project, said separately from
        # liveness so a launch's own record carries the answer without a reader
        # having to infer it from a process probe.
        "producer_armed": watcher_live,
        # The last failed start, while it still stands: the reason the project
        # has no producer, kept where the launch record and the obligations
        # derivation both read it.
        "producer_start_failure": start_failure,
        "watcher": dict(registration),
        "session": session,
        "session_attached": attached,
        # Whether this session armed a follower that has since been released,
        # as distinct from one it never armed. Only the released case may keep
        # dispatching on the strength of a live watcher process.
        "session_follower_released": bool(delivery and delivery["released"]),
        "follower": {} if delivery is None else delivery["follower"],
    }


# ── Watcher user service ────────────────────────────────────────────────────


WATCH_UNIT_TEMPLATE = """\
[Unit]
Description=reckon crew watcher for {project}
After=network.target

[Service]
Type=simple
WorkingDirectory={working_directory}
Environment="PATH={path}"
Environment="{unit_variable}={unit}"
{environment}\
ExecStart={exec_start}
StandardOutput=append:{log_file}
StandardError=append:{log_file}
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
"""


def _reckon_console_script() -> str:
    """Return the absolute path of the reckon console script to run.

    Both callers need the absolute path: the watcher unit runs without a shell,
    so its ExecStart cannot depend on PATH, and the follower attach line is
    armed by a shell that does not carry the interpreter's bin directory on
    PATH. The interpreter's own bin directory is preferred because it pins the
    caller to the environment the command was invoked from, and it is taken
    without resolving ``sys.executable`` because a virtualenv's interpreter is
    a symlink into the base distribution -- resolving it would leave the
    virtualenv, and the console script with it, behind.
    """
    sibling = Path(sys.executable).parent / "reckon"
    if sibling.is_file():
        return str(sibling)
    discovered = shutil.which("reckon")
    if discovered:
        return os.path.abspath(discovered)
    raise CrewError(
        "the 'reckon' console script is not beside the running interpreter "
        "and is not on PATH"
    )


def _watcher_search_path(config: Mapping[str, Any]) -> str:
    """Return the PATH a project's watcher must run with.

    The measured fault: a watcher unit ran seven hours with the backend
    directory absent from PATH, so every wait-lift it issued died at exec while
    the pointer kept reading ``working``. The PATH here is the one the launch
    would search — the resolved backend executables' own directories first —
    so a lift started by this watcher can resolve what a dispatch can.
    """
    from reckon.crew.dispatch import assert_routable_backends_resolvable

    resolved = assert_routable_backends_resolvable("<watcher>", config)
    directories = [str(Path(row["executable"]).parent) for row in resolved]
    current = (os.environ.get("PATH") or os.defpath).split(os.pathsep)
    return os.pathsep.join(
        dict.fromkeys(directory for directory in [*directories, *current] if directory)
    )


def _watcher_service_environment(config: Mapping[str, Any]) -> dict[str, str]:
    """Return the environment the watcher unit must carry."""
    environment = {"PATH": _watcher_search_path(config)}
    config_home = os.environ.get("RECKON_HOME")
    if config_home:
        # Forward the config home so the unit resolves the same mounts and run
        # pointers as the shell that ensured it, rather than the account
        # default it would otherwise fall back to.
        environment["RECKON_HOME"] = str(Path(config_home).expanduser().resolve())
    return environment


def render_watch_unit(
    project: str,
    *,
    environment: Mapping[str, str],
    executable: str | None = None,
) -> str:
    """Render the systemd user unit that runs one project's watcher."""
    from reckon import service

    return service.render_watch_unit(
        project=project,
        template=WATCH_UNIT_TEMPLATE,
        unit_name=watch_unit_name(project),
        unit_variable=WATCH_UNIT_ENV,
        log_file=watch_log_path(project),
        environment=environment,
        executable=executable or _reckon_console_script(),
    )


def _register_watch_unit(project: str, unit: str) -> dict[str, Any]:
    """Record the unit name in the project's watcher registration.

    Written only while the seat is free, and non-blocking: when the seat is held,
    the watcher holding it is authoritative and records the unit itself from
    its own environment, so a registration never ends up with no live writer
    behind it. A held seat is reported rather than overwritten.
    """
    path = watch_lock_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            held = _read_watch_record(handle)
            return {
                "registered": False,
                "reason": "seat-held",
                "unit": held.get("unit") or unit,
            }
        record = _read_watch_record(handle)
        record["project"] = project
        record["unit"] = unit
        _write_watch_record(handle, record)
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return {"registered": True, "reason": "written", "unit": unit}


def _service_manager_unreachable(error: BaseException) -> bool:
    """Report whether an arming failure means the service bus cannot be reached.

    Only an unreachable manager is a reason to arm the watcher another way; a
    unit the manager refused on its merits must still raise, or the fallback
    would replace a diagnosis with a process nobody asked for. The markers are
    the ones systemd and logind print when the per-user manager is gone:
    ``Failed to connect to bus: Connection refused`` after a client restart,
    ``No such file or directory`` when the bus socket has been removed, and the
    launcher's own ``is not available on this host`` when it is absent entirely.
    """
    detail = str(error).lower()
    return any(
        marker in detail
        for marker in (
            "failed to connect to bus",
            "connection refused",
            "connection reset by peer",
            "transport endpoint is not connected",
            "is not available on this host",
        )
    )


def _arm_watcher_as_process(project: str) -> Mapping[str, Any]:
    """Start the project's watcher as a plain background process.

    The same producer the dispatch path arms, so the fallback reuses one watcher
    implementation rather than adding a second: it takes the seat once, replaces
    a seat whose supervisor has died, and reports liveness rather than raising.
    Imported lazily because the dispatch path imports this module.

    A process nothing supervises is a process whose death leaves no record, so
    the log a watcher keeps matters as much on this route as on the dispatch
    path's. Both go through :func:`dispatch._ensure_watch_producer`, which
    names the file the watcher's output belongs in on the argv it spawns, so
    this route names nothing itself and the two cannot drift.
    """
    from reckon.crew.dispatch import _ensure_watch_producer

    return _ensure_watch_producer(project)


# The interval between the two restart count readings ``ensure`` takes of a
# unit it found already active, in seconds. It is longer than the fastest cycle
# a producer unit has been measured at, so a unit cycling that fast cannot read
# the same count on both readings. A cycle slower than this can, and is not
# claimed here.
WATCH_RESTART_SAMPLE_INTERVAL = 10.0


def _read_unit_restart_count(manager: Any, project: str) -> int | None:
    """Read a unit's restart count through the manager, if it can answer.

    A manager with no reader leaves the count unknown rather than reporting a
    zero, which is what keeps a test double written before the property existed
    from reading as a unit that has never restarted.
    """
    reader = getattr(manager, "restart_count", None)
    if reader is None:
        return None
    try:
        value = reader(project)
    except (RuntimeError, OSError, ValueError, TypeError):
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _unit_restart_readings(
    manager: Any,
    project: str,
    *,
    sleeper: Callable[[float], None],
    interval: float = WATCH_RESTART_SAMPLE_INTERVAL,
) -> tuple[bool, int | None, int | None]:
    """Take two restart-count readings a sample interval apart.

    Returns whether the count rose between them, with both readings. A first
    count the manager cannot read ends the sample before the interval is spent:
    there is nothing to compare, and waiting for a second unreadable reading
    would cost the wait for no answer. A count unreadable only on the second
    reading is reported as not rising, because a missing reading is neither
    evidence of a healthy unit nor of a cycling one.
    """
    before = _read_unit_restart_count(manager, project)
    if before is None:
        return False, None, None
    sleeper(interval)
    after = _read_unit_restart_count(manager, project)
    rising = after is not None and after > before
    return rising, before, after


# ── A seat whose holder produces nothing ────────────────────────────────────


@dataclass(frozen=True)
class SeatLockHolder:
    """One process whose flock holds a watch lock, as the kernel reports it."""

    pid: int
    command: str


def _lock_identity(path: Path) -> tuple[int, int, int] | None:
    """The (device major, device minor, inode) a lock entry would name."""
    try:
        status = path.stat()
    except OSError:
        return None
    return os.major(status.st_dev), os.minor(status.st_dev), status.st_ino


def _command_line(pid: int) -> str:
    """A process's command line, for the sentence a coordinator acts on.

    Read through the fleet supervisor's own collector rather than a second copy
    of the ``/proc/<pid>/cmdline`` parse, so a holder is described exactly as a
    supervised process is, and there is one place that knows the format.
    """
    from reckon.crew.fleet_supervisor import process_cmdline

    return " ".join(process_cmdline(pid) or ())


def _lock_entry_pids(text: str, identity: tuple[int, int, int]) -> list[int]:
    """Pids whose FLOCK entry names this device and inode.

    ``/proc/locks`` carries one line per held lock, as ``<id>: FLOCK ADVISORY
    WRITE <pid> <major>:<minor>:<inode> <start> <end>`` with the device in hex.
    Only the kernel's lock table says who *holds* a lock, so a holder is chosen
    from this and nothing else: an open descriptor says the file is reachable
    by a process, not that the process took the lock.
    """
    major, minor, inode = identity
    pids: list[int] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 6 or fields[1] != "FLOCK":
            continue
        target = fields[5].split(":")
        if len(target) != 3:
            continue
        try:
            entry = (int(target[0], 16), int(target[1], 16), int(target[2]))
            pid = int(fields[4])
        except ValueError:
            continue
        if entry == (major, minor, inode) and pid > 0 and pid not in pids:
            pids.append(pid)
    return pids


def seat_lock_holders(
    project: str, *, locks_path: Path | str = "/proc/locks"
) -> list[SeatLockHolder]:
    """The processes whose flock holds a project's watch lock.

    Read from the kernel's lock table, never from ``/proc/<pid>/fd``: a process
    that has the lock file open and released its flock, or never took one,
    lists there exactly like the producer that holds the seat, and choosing a
    pid to stop from that list would signal a reader.
    """
    identity = _lock_identity(watch_lock_path(project))
    if identity is None:
        return []
    try:
        text = Path(locks_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [
        SeatLockHolder(pid, _command_line(pid))
        for pid in _lock_entry_pids(text, identity)
    ]


def _seat_is_held(project: str) -> bool:
    """Whether another process holds the project's watch lock right now."""
    path = watch_lock_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def _elapsed_span(seconds: int) -> str:
    """Render an elapsed span with its seconds, for a row about one tick.

    A tick is read once when it runs long and once when it ends, so the reading
    a reader compares is the exact span rather than a rounded one: ``3m0s`` then
    ``3m41s`` says the station moved, where ``3m`` twice says nothing. Past an
    hour the seconds are noise and the hour is the figure.
    """
    minutes, secs = divmod(max(0, int(seconds)), 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m{secs}s" if minutes else f"{secs}s"


@dataclass
class ProducerSnapshotNotices:
    """Bounded loss and recovery notices from the publication a pane reads.

    Station documents stand until work changes, so their heartbeat measures
    publication health. A session without a station reads its producer snapshot
    instead. Missing timestamps cannot establish an age or prove a recovery.

    The station's independent health publication keeps its beat and tick
    visible while a long derivation holds the obligation export. A local
    station can also answer without a session document. One row is drawn per
    slow tick, and one when it ends.
    """

    project: str
    session: str | None
    clock: Callable[[], float] = time.monotonic
    sampled_at: float | None = None
    reported_at: float | None = None
    lost: bool = False
    # Set once the pane has reported an aged snapshot whose recorded producer
    # is still running. Nothing is lost, so the row is a status record the pane
    # does not print, and it is drawn once rather than repeated at the bound.
    reported_live_stale: bool = False
    # The start instant of the slow tick this pane already reported, so a
    # sample inside the same tick draws nothing and a tick that ends and is
    # replaced by a fresh long one is news again. Empty when the store named no
    # start instant, which still reports the one tick it read.
    slow_tick: str | None = None

    def poll(self) -> list[dict[str, Any]]:
        from reckon.crew import obligation_snapshot as snapshots

        if self.session is None:
            return []
        moment = self.clock()
        if (
            self.sampled_at is not None
            and moment - self.sampled_at < snapshots.STAT_IDENTITY_INTERVAL_SECONDS
        ):
            return []
        self.sampled_at = moment
        station = snapshots.read_station_answer(self.project, self.session)
        tick = station
        if station is not None and station["source"] == "snapshot":
            tick = snapshots.read_station_tick() or station
        if tick is not None and not tick["stale"]:
            # A fresh beat is a station alive now, whatever the export says, so
            # the tick alone decides what to draw and the loss path is not
            # reached.
            return self._alive_tick_rows(tick)
        document = snapshots.read_snapshot(self.project, self.session)
        if station is not None:
            age = station["heartbeat_age_seconds"]
            bound = snapshots.STATION_STALE_SECONDS
        if station is None or (station["source"] == "snapshot" and station["stale"]):
            own_age = snapshots.snapshot_age_seconds(document)
            if station is None or (
                own_age is not None and own_age <= snapshots.FRESHNESS_WINDOW_SECONDS
            ):
                age = own_age
                bound = snapshots.FRESHNESS_WINDOW_SECONDS
        if age is None:
            return []
        if age > bound:
            return self._older_than_bound(
                moment, age=age, bound=bound, document=document
            )
        if self.lost:
            self.lost = False
            self.reported_at = None
            self.reported_live_stale = False
            details = {
                "event": "producer-restored",
                "line": f"producer {self.project} restored: snapshot age {age}s",
            }
            return [self._notice(details, age=age, bound=bound)]
        self.reported_live_stale = False
        return []

    def _older_than_bound(
        self,
        moment: float,
        *,
        age: int,
        bound: float,
        document: Mapping[str, Any] | None,
    ) -> list[dict[str, Any]]:
        """The rows for an aged publication, told apart by its recorded producer.

        An aged snapshot is not by itself a lost producer. The process that
        published it can be running while nothing republished -- a station
        working through a long tick, or a session with no station at all -- so
        the recorded process decides the reading, as the obligations hook
        already does. A live producer earns one status record that names the age
        and carries no remedy, and the pane does not print it. A recorded
        process that has stopped is a loss, drawn once rather than repeated at
        the bound: repeating it drew about 120 rows in one pane while nothing
        needed re-arming. Only a publication that records no process keeps the
        old cadence, because its age is then the only evidence a reader has.
        """
        pid = None
        if isinstance(document, Mapping):
            producer = document.get("producer")
            if isinstance(producer, Mapping):
                pid = producer.get("pid")
        if pid is not None:
            if self._recorded_producer_runs(document):
                if self.reported_live_stale:
                    return []
                self.reported_live_stale = True
                self.lost = False
                self.reported_at = None
                details = {
                    "event": "producer-slow",
                    # Nothing is wrong with the process, so the pane is not
                    # handed a line; the JSON stream keeps the age and pid.
                    "pane_line": False,
                    "pid": pid,
                    "line": (
                        f"producer {self.project} slow: snapshot age {age}s "
                        f"exceeds {bound:g}s, but producer pid {pid} is running, "
                        "so no restart is needed"
                    ),
                }
                return [self._notice(details, age=age, bound=bound)]
            # The recorded process has stopped: a loss, drawn once per episode.
            if self.lost:
                return []
        else:
            # No process recorded, so age alone is the evidence and the remedy
            # is repeated at its bound, as it always was.
            if self.reported_at is not None and moment - self.reported_at < bound:
                return []
            self.reported_at = moment
        self.lost = True
        self.reported_live_stale = False
        remedy = watcher_ensure_line(self.project)
        details = {
            "event": "producer-lost",
            "remedy": remedy,
            "line": (
                f"producer {self.project} lost: snapshot age {age}s "
                f"exceeds {bound:g}s; re-arm with: {remedy}"
            ),
        }
        return [self._notice(details, age=age, bound=bound)]

    def _recorded_producer_runs(self, document: Mapping[str, Any] | None) -> bool:
        """Whether the process a snapshot records is alive on this host.

        A producer on another node records that node's pid, which this process
        table cannot answer for, so a live foreign seat stands in for it: an
        absent local pid is not evidence of absence, and the loss is left to
        the reader that can see that producer.
        """
        from reckon.crew import obligation_snapshot as snapshots

        producer = {}
        if isinstance(document, Mapping):
            recorded = document.get("producer")
            if isinstance(recorded, Mapping):
                producer = recorded
        if snapshots._records_the_live_producer(producer):
            return True
        host, _ = snapshots.live_foreign_seat(self.project)
        return bool(host)

    def _alive_tick_rows(self, own: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Rows for a station whose own reading shows a fresh beat.

        The tick's age and stage are the work the station is doing, so a tick
        past the window draws one row naming both and carrying no remedy:
        nothing is wrong with the process, and cycling it would drop the refresh
        in flight. Once the pane has drawn a slow row or a loss, the first
        sample that finds the station current again draws one recovery row --
        a station that was only slow never drew a loss to restore, and draws
        nothing here.
        """
        from reckon.crew import obligation_snapshot as snapshots

        tick_age = own["tick_age_seconds"]
        stage = str(own["tick_stage"] or "")
        bound = snapshots.STATION_STALE_SECONDS
        if tick_age is not None and tick_age > bound:
            tick = str(own["tick_started_at"] or stage)
            if self.slow_tick == tick:
                return []
            self.slow_tick = tick
            return [
                self._notice(
                    {
                        "event": "producer-slow",
                        # A slow tick asks nothing of anyone, so the pane does
                        # not print it; the JSON stream keeps the reading.
                        "pane_line": False,
                        "stage": stage,
                        "line": (
                            f"producer {self.project} slow: its tick has run "
                            f"{_elapsed_span(tick_age)}"
                            + (f" in the {stage} stage" if stage else "")
                            + ", so no restart is needed"
                        ),
                    },
                    age=tick_age,
                    bound=bound,
                )
            ]
        if self.slow_tick is None and not self.lost:
            # A current publication ends any quiet stretch without a row: a
            # live producer that was merely ageing drew no loss to undo.
            self.reported_live_stale = False
            return []
        recovered_from_loss = self.lost
        self.slow_tick = None
        self.lost = False
        self.reported_at = None
        self.reported_live_stale = False
        return [
            self._notice(
                {
                    "event": "producer-restored",
                    # Only the end of a loss the pane printed is news; the end
                    # of a slow tick it did not print is not.
                    "pane_line": recovered_from_loss,
                    "line": (
                        f"producer {self.project} restored: snapshot age "
                        f"{own['heartbeat_age_seconds']}s"
                    ),
                },
                age=own["heartbeat_age_seconds"],
                bound=bound,
            )
        ]

    def _notice(
        self, details: Mapping[str, Any], *, age: int, bound: float
    ) -> dict[str, Any]:
        """One producer-health row, in the shape every notice on this channel has."""
        return {
            "project": self.project,
            "session": self.session,
            "run_id": None,
            "age_seconds": age,
            "bound_seconds": bound,
            **details,
        }


def _producer_snapshot_stale(project: str, registration: Mapping[str, Any]) -> bool:
    """Whether a project's producer snapshot is stale past its bound.

    A registration naming no producer is the absence a stale snapshot leaves
    behind, so it reads stale. A registration naming a producer on another host
    answers nothing from this one — its pid belongs to another kernel and its
    lease lies on the shared home, judged there — so it is left to the reader
    that can see it. Locally the
    bound is the producer's own lease: its poll loop exits once the lease
    lapses, so a lease a full interval behind its renewal names a producer that
    should already have given the seat up.
    """
    from reckon.crew import runs

    if not registration or not registration.get("pid"):
        return True
    host = str(registration.get("host") or "")
    if host and host != socket.gethostname():
        return False
    return runs.watch_lease_lapsed(project)


def _stop_seat_holder(holder: SeatLockHolder, *, project: str) -> list[str]:
    """Stop one stale producer: SIGTERM, then SIGKILL once the window passes.

    The contention window is the claim's own: it is how long a producer waits
    for a seat another process is releasing, so a holder that has not let go
    within it is not on its way out and is killed. The signals sent are
    returned rather than only logged, so the caller reports what it did.

    Delivery goes through ``signal_worker``, the crew's one home for
    ``os.kill``: a holder named from the lock table is a pid from a scan, which
    is exactly the target whose group membership that function refuses to
    assume, and a second signalling path here would be a kill the attribution
    scan could not see.
    """
    from reckon.crew import runs
    from reckon.crew.process_signal import signal_worker

    sent: list[str] = []
    if not signal_worker(
        holder.pid, signal.SIGTERM, reason="watch-seat-reclaim", project=project
    ):
        return sent
    sent.append("SIGTERM")
    deadline = time.monotonic() + runs._CLAIM_CONTENTION_SECONDS
    while time.monotonic() < deadline:
        if process_alive(holder.pid) is False:
            return sent
        time.sleep(0.05)
    if signal_worker(
        holder.pid, signal.SIGKILL, reason="watch-seat-reclaim", project=project
    ):
        sent.append("SIGKILL")
    return sent


def _reclaim_stale_seat(project: str) -> dict[str, Any] | None:
    """Resolve a held seat whose producer is producing nothing.

    ``None`` when there is nothing to act on: the seat is free, its producer
    snapshot is fresh, or no holder could be resolved from the kernel's lock
    table — the last because a stop chosen without an identified holder is a
    guess about somebody else's process.

    A holder that is this project's producer is reported stuck and stopped, so
    the arming that follows takes a free seat. Any other holder is reported
    under ``seat-held-by-non-producer`` and left alive: a process that is not
    this project's producer is not this command's to kill.
    """
    from reckon.crew import runs

    if not _seat_is_held(project):
        return None
    registration = runs.read_watch_registration(project)
    if not _producer_snapshot_stale(project, registration):
        return None
    holders = seat_lock_holders(project)
    if not holders:
        return None
    host = str(registration.get("host") or "")
    local = not host or host == socket.gethostname()
    try:
        producer_pid = int(registration.get("pid") or 0)
    except (TypeError, ValueError):
        producer_pid = 0
    producers = [h for h in holders if local and producer_pid and h.pid == producer_pid]
    named = [{"pid": holder.pid, "command": holder.command} for holder in holders]
    if not producers:
        return {
            "reason": "seat-held-by-non-producer",
            "holders": named,
            "stopped": [],
        }
    stopped = [
        {
            "pid": holder.pid,
            "command": holder.command,
            "signals": _stop_seat_holder(holder, project=project),
        }
        for holder in producers
    ]
    return {
        "reason": "seat-held-by-stuck-producer",
        "holders": named,
        "stopped": stopped,
    }


def ensure_watcher_service(
    project: str,
    *,
    manager: Any | None = None,
    config: Mapping[str, Any] | None = None,
    restart: bool = False,
    producer: Callable[[str], Mapping[str, Any]] | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Start or restart a project's watcher as an idempotent user service.

    A serving producer is reported without starting anything, even when the
    local unit is inactive or its definition changed. A producer may be running
    outside this host's service manager. Cycling one deliberately requires
    releasing its seat before ensuring it again.

    Arming also survives a manager that cannot be reached. The user manager is a
    single point of failure for a command whose whole job is to leave a watcher
    behind: a watcher started as a plain process lifts on every tick exactly as
    the service would, so a bus failure falls back to that path rather than
    raising and leaving the project unwatched. The result names which path armed
    the watcher, and why, in fields a caller reads rather than in prose.

    A host that will not enable lingering falls back the same way. Measured
    2026-09-25 on a fleet compute node, ``loginctl enable-linger`` answered
    ``Could not enable linger: No such device or address``; a unit that stops at
    logout is worse than no unit at all for a coordinator that has already been
    told a watcher is durable, so the watcher is placed in the session that owns
    it instead of raising. The failure is named in the `detail` sentence because
    the two causes of a fallback read differently to a person.

    The fallback is deliberately narrow — a unit the manager refused on its
    merits still raises — and ``producer`` is the seam that lets a caller supply
    a process arming, so a test exercises this path without starting a watcher.

    A unit found already active on an unchanged definition is additionally
    sampled: its restart count is read twice a sample interval apart, and a count
    that rose between the readings is reported as cycling rather than as healthy,
    with both readings. This is the fault a person is told a live watcher has
    while systemd is restarting it under them; the count is read through
    ``manager`` so the watch module does not become a second systemd client, and
    ``sleeper`` is the seam that lets a test supply the interval instead of
    waiting it out. A unit this call starts is not sampled, because a fresh count
    says nothing about a cycle the next dispatch would see.
    """
    from reckon import flight, service

    service_manager = (
        manager
        if manager is not None
        else service.SystemdUserUnitManager(watch_unit_name, watch_log_path)
    )
    if manager is None:
        # A real unit is written to the account's systemd directory, which a
        # throwaway configuration home must never cause. Imported lazily so the
        # read-only surfaces of this module do not depend on the arming path.
        from reckon.crew.dispatch import _refuse_arming_under_a_throwaway_home

        _refuse_arming_under_a_throwaway_home(project)
    resolved_config = (
        config if config is not None else flight.resolve(project=project).config
    )
    environment = _watcher_service_environment(resolved_config)
    # Rendering and writing the unit touch no bus, so a failure here is a real
    # one about the account's own filesystem and never a reason to fall back.
    content = render_watch_unit(project, environment=environment)
    path, changed = service_manager.write_unit(project, content)

    # A held seat whose holder produces nothing is resolved before the unit is
    # started, so the producer the start launches takes a free seat instead of
    # colliding with the process it exists to replace.
    seat = _reclaim_stale_seat(project)
    if seat is not None and seat["reason"] == "seat-held-by-non-producer":
        return {
            "project": project,
            "unit": watch_unit_name(project),
            "unit_path": str(path),
            "unit_changed": bool(changed),
            "service_active": False,
            "started": False,
            "cycling": False,
            "restart_count_before": None,
            "restart_count_after": None,
            "detail": (
                f"the seat for {project} is held by a process that is not its "
                "producer, so nothing was started and nothing was stopped: "
                + ", ".join(
                    f"pid {row['pid']} ({row['command'] or 'command line unreadable'})"
                    for row in seat["holders"]
                )
            ),
            "environment": environment,
            "lingering": None,
            "registration": {
                "registered": False,
                "reason": "seat-held-by-non-producer",
                "holders": seat["holders"],
            },
            "watcher_live": watch_state(project)["watcher_live"],
            "path": "none",
            "fallback_reason": None,
            "seat": seat,
            "ensure_line": watcher_ensure_line(project),
        }

    state = watch_state(project)
    if state["watcher_live"]:
        watcher = state["watcher"]
        return {
            **state,
            "project": project,
            "unit": watch_unit_name(project),
            "unit_path": str(path),
            "unit_changed": bool(changed),
            "service_active": None,
            "started": False,
            "cycling": False,
            "restart_count_before": None,
            "restart_count_after": None,
            "detail": (
                f"producer for {project} is already live: pid {watcher.get('pid')} "
                f"on {watcher.get('host') or 'this host'}; started nothing"
            ),
            "environment": environment,
            "lingering": None,
            "registration": {"registered": False, "reason": "seat-held"},
            "path": "existing",
            "fallback_reason": None,
            "seat": seat,
        }

    try:
        was_active = service_manager.active(project)
        # Lingering is settled before the unit starts, not after: a manager that
        # will not keep this account's units past logout is a reason to place the
        # watcher outside the manager, and settling this first keeps the seat free
        # for the process that then takes it. Checking after the start would leave
        # a service holding the seat that the fallback could not displace.
        lingering: bool | None = None
        if LINGER_IF_REQUIRED and hasattr(service_manager, "lingering"):
            lingering = bool(service_manager.lingering())
            if not lingering:
                service_manager.enable_linger()
                lingering = bool(service_manager.lingering())
        start_required = bool(changed or restart or not was_active)
        if start_required:
            # 'enable --now' leaves an already-running unit on its old
            # definition, so a rewritten active unit needs an explicit restart.
            service_manager.start(
                project, restart=bool(restart or (changed and was_active))
            )
    except Exception as error:
        from reckon import service

        if isinstance(error, service.LingerUnavailableError):
            return _watcher_armed_as_process(
                project,
                error=error,
                unit_path=path,
                unit_changed=bool(changed),
                environment=environment,
                producer=producer or _arm_watcher_as_process,
                cause=_LINGER_FALLBACK_CAUSE,
                seat=seat,
            )
        if not _service_manager_unreachable(error):
            raise
        return _watcher_armed_as_process(
            project,
            error=error,
            unit_path=path,
            unit_changed=bool(changed),
            environment=environment,
            producer=producer or _arm_watcher_as_process,
            seat=seat,
        )

    cycling = False
    restart_before: int | None = None
    restart_after: int | None = None
    if not start_required:
        # Only an already-active, unchanged unit is sampled. A unit this call
        # just started has a fresh count that says nothing about a cycle the
        # next dispatch would see, and the reading costs the sample interval.
        cycling, restart_before, restart_after = _unit_restart_readings(
            service_manager, project, sleeper=sleeper or time.sleep
        )

    registration = _register_watch_unit(project, watch_unit_name(project))
    if cycling:
        detail = (
            f"{watch_unit_name(project)} is cycling: its restart count rose from "
            f"{restart_before} to {restart_after} over "
            f"{WATCH_RESTART_SAMPLE_INTERVAL:g}s"
        )
    elif start_required:
        detail = (
            f"restarted {watch_unit_name(project)} onto a rewritten unit"
            if changed and was_active
            else f"started {watch_unit_name(project)}"
        )
    else:
        detail = (
            f"{watch_unit_name(project)} is already active on an unchanged unit; "
            "started nothing"
        )
    if seat is not None and seat["reason"] == "seat-held-by-stuck-producer":
        detail += (
            "; reclaimed the seat from a producer that was producing nothing: "
            + ", ".join(
                f"pid {row['pid']} ({row['command'] or 'command line unreadable'}"
                f", {' then '.join(row['signals']) or 'already gone'})"
                for row in seat["stopped"]
            )
        )
    return {
        "project": project,
        "unit": watch_unit_name(project),
        "unit_path": str(path),
        "unit_changed": bool(changed),
        "service_active": was_active or start_required,
        "started": start_required,
        "detail": detail,
        "cycling": cycling,
        "restart_count_before": restart_before,
        "restart_count_after": restart_after,
        "environment": environment,
        "lingering": lingering,
        "registration": registration,
        "watcher_live": watch_state(project)["watcher_live"],
        # Which path armed the watcher, as a field rather than prose: a caller
        # acts on a value instead of parsing a sentence out of ``detail``.
        "path": "service",
        "fallback_reason": None,
        "seat": seat,
        "ensure_line": watcher_ensure_line(project),
    }


# The two reasons a service arming is abandoned for a plain process. Named
# rather than inlined so the sentence a coordinator reads distinguishes them,
# and so a caller deciding whether a fallback is expected can match on the
# value instead of on a phrase, which drifts.
_SERVICE_UNREACHABLE_CAUSE = "the service manager could not be reached"
_LINGER_FALLBACK_CAUSE = (
    "lingering could not be enabled, so a unit would stop at this account's logout"
)


def _watcher_armed_as_process(
    project: str,
    *,
    error: BaseException,
    unit_path: Path,
    unit_changed: bool,
    environment: Mapping[str, str],
    producer: Callable[[str], Mapping[str, Any]],
    cause: str = _SERVICE_UNREACHABLE_CAUSE,
    seat: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Arm the watcher as a plain process after the service path was refused.

    The result keeps the shape the service path returns, so a caller reads one
    result either way, and states the fallback in three fields: ``path``, the
    failure that forced it, and whether a watcher is live afterwards. The
    producer reports liveness rather than raising, so a fallback that could not
    start a watcher reads as ``watcher_live`` false with the reason beside it,
    which is the same shape the dispatch path reports.

    ``cause`` names which failure forced the fallback, because two do: a manager
    that cannot be reached, and one that will not keep this account's units past
    logout. The error text alone does not say which, and the sentence a coordinator
    reads has to.
    """
    state = producer(project)
    registration = _register_watch_unit(project, watch_unit_name(project))
    live = bool(state.get("watcher_live"))
    reason = " ".join(str(error).split())
    return {
        "project": project,
        "unit": watch_unit_name(project),
        "unit_path": str(unit_path),
        "unit_changed": bool(unit_changed),
        "service_active": False,
        "started": live,
        "cycling": False,
        "restart_count_before": None,
        "restart_count_after": None,
        "detail": (
            f"{cause} ({reason}); "
            + (
                f"armed the watcher for {project} as a plain background process"
                if live
                else f"a plain background watcher for {project} is not live either"
            )
        ),
        "environment": environment,
        "lingering": None,
        "registration": registration,
        "watcher_live": live,
        "path": "fallback",
        "fallback_reason": reason,
        "seat": seat,
        "ensure_line": watcher_ensure_line(project),
    }


# Every state the watch surface can emit, split by whether a coordinator has to
# act on it. The first set is the vocabulary a reader acts on the sight of; the
# second is progress and is not news on its own. The split used to feed a
# follower state filter, which is gone — a follower now delivers every
# transition — but the vocabulary remains the one the surface knows, and tests
# still assert every emitted state lands in it.
WATCH_ATTENTION_STATES = (
    "complete",
    "blocked",
    "failed",
    "launch-failed",
    "stalled",
    "stopped",
    "abandoned",
    "lane-event",
    "completed_unpromoted",
    "unknown",
    "unreadable",
    "exited-unfinished",
    # The classification a worker records when its own exit ended it before a
    # manifest reached an outcome. It is read as a blocked row, so the state
    # word belongs to the vocabulary a reader acts on rather than being
    # classified as an unknown verdict.",
    "cut-off",
    "wait-aged",
)
WATCH_PROGRESS_STATES = (
    "dispatched",
    "working",
    "running",
    "waiting",
    "promoted",
    "recorded",
)


def _watch_arming_line(project: str) -> str:
    """Return the exact shell-safe command a dispatch payload carries."""
    return f"reckon crew watch --project {shlex.quote(project)}"


# The unit exports this into the watcher's own environment, so the seat record
# a service-armed watcher claims names the unit that will replace it. Read from
# the environment rather than passed as an argument: the watcher's argv is the
# arming contract a person copies, and a path-only flag would appear there.
WATCH_UNIT_ENV = "RECKON_WATCH_UNIT"

# A watcher holds its seat for as long as it runs, so a service that dies at
# logout is the fault this deployment exists to remove: none of the units it
# owns come back, and the project reads as watched until the next dispatch
# refuses. Lingering is what keeps a user manager alive past the last session.
LINGER_IF_REQUIRED = True

# The arming path sets this to the file the watcher it starts must append its
# stdout and stderr to, and the watcher reads it when it takes its seat. Read
# from the environment for the same reason the unit name is: the watcher's argv
# is the arming contract a person copies, and a path-only flag would appear
# there. A watcher a service manager started leaves it unset, because systemd
# already appends the unit's output to that same file.
WATCH_LOG_ENV = "RECKON_WATCH_LOG"

# A watcher's own log is diagnostic, not a ledger, so it is bounded: the file is
# rotated to a single ``.1`` sibling once it passes this size, which keeps the
# most recent output a reader needs to date a producer's death without letting
# an unmanaged watcher fill the shared home over months.
WATCH_LOG_MAX_BYTES = 2 * 1024 * 1024


def ensure_placement_reservation(
    *,
    session: str | None = None,
    project: str | None = None,
    runner: Any | None = None,
    alive_probe: Any | None = None,
) -> dict[str, Any]:
    """Hold the placement reservation if absent, and report it if present.

    The reservation is a durable shared resource of the same kind as the model
    serve and the project watcher, so it is managed the same way: an ensure
    command that is safe to run twice, holding the resource once and reporting
    it afterwards. Its job id is published into the shared crew state rather
    than held in the session that ran the command, because a job id in one
    session's memory is invisible to every other session and each would hold
    its own reservation.
    """
    from reckon.crew import placement as placement_module

    result = placement_module.ensure_reservation(
        session=session, project=project, runner=runner, alive_probe=alive_probe
    )
    result["ensure_line"] = placement_ensure_line()
    return result


def placement_ensure_line() -> str:
    """Return the command that holds or reports the placement reservation."""
    return "reckon crew placement --ensure"


def watch_unit_name(project: str) -> str:
    """Return the systemd user unit that runs one project's watcher service."""
    readable = re.sub(r"[^A-Za-z0-9._-]", "-", project).strip("-") or "project"
    return f"reckon-watch-{readable}.service"


def watch_log_path(project: str) -> Path:
    """Return the file a project's watcher appends its output to.

    One path serves both arming routes, so a reader who finds a dead seat finds
    that producer's last words whichever way it was started: a service manager
    appends the unit's stdout and stderr here, and an unmanaged watcher adopts
    the same file when it takes its seat.
    """
    return _config_home() / "logs" / f"watch-{watch_unit_name(project)}.log"


class _WatchLogStream:
    """A stdout/stderr stand-in that appends timestamped lines to a file.

    A watcher's log is read after the fact, so every line it carries has to say
    when it arrived — otherwise a traceback says what killed the producer but
    not whether that was an hour or a week ago. The file is rotated to a single
    ``.1`` sibling once it passes :data:`WATCH_LOG_MAX_BYTES`, so a watcher left
    running for months cannot fill the shared home.

    Accepts bytes as well as text because a library writing to ``sys.stdout``
    may reach for a binary writer once it sees a non-tty stream, and silently
    dropping those writes would lose exactly the diagnostics this exists for.
    """

    def __init__(self, path: Path, *, max_bytes: int = WATCH_LOG_MAX_BYTES) -> None:
        self.path = Path(path)
        self.max_bytes = max_bytes
        self._handle = None
        # The descriptors this stream owns once it is adopted. They are kept
        # because rotation replaces the file: a descriptor pointed at the log
        # once keeps writing the rotated-away inode, so a library's unbuffered
        # write or the interpreter's own traceback would be lost from the log a
        # reader opens.
        self._descriptors: tuple[int, ...] = ()
        self._at_line_start = True
        self._open()

    def _open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            oversized = self.path.stat().st_size >= self.max_bytes
        except FileNotFoundError:
            oversized = False
        if oversized:
            self.path.replace(self.path.with_name(f"{self.path.name}.1"))
        self._handle = self.path.open("a", encoding="utf-8", errors="replace")

    def adopt_descriptors(self, descriptors: Iterable[int]) -> None:
        """Send these process descriptors to this stream's file, and keep them.

        Called by :func:`_adopt_watch_log` once, when the watcher takes its seat.
        Keeping them is what makes the redirection survive rotation: the file a
        descriptor was pointed at is renamed away when the log rotates, so a
        descriptor pointed once and never re-pointed writes an inode nothing
        reads.
        """
        self._descriptors = tuple(descriptors)
        self._point_descriptors()

    def _point_descriptors(self) -> None:
        source = self._handle.fileno()
        for target in self._descriptors:
            try:
                os.dup2(source, target)
            except OSError:
                continue

    def _rotate_if_needed(self) -> None:
        try:
            size = self._handle.tell()
        except (OSError, ValueError):
            return
        if size < self.max_bytes:
            return
        self._handle.close()
        self.path.replace(self.path.with_name(f"{self.path.name}.1"))
        self._handle = self.path.open("a", encoding="utf-8", errors="replace")
        # Re-point every adopted descriptor at the new file. Without this the
        # descriptors keep the rotated-away inode, so a traceback or an
        # unbuffered library write after the first rotation never reaches the
        # log a reader opens.
        self._point_descriptors()

    def write(self, text: Any) -> int:
        if isinstance(text, (bytes, bytearray)):
            text = bytes(text).decode("utf-8", "replace")
        pieces: list[str] = []
        for line in str(text).splitlines(keepends=True):
            if self._at_line_start and line.strip():
                pieces.append(f"[{_utc_now()}] ")
            pieces.append(line)
            self._at_line_start = line.endswith("\n")
        self._rotate_if_needed()
        self._handle.write("".join(pieces))
        self._handle.flush()
        return len(text)

    def flush(self) -> None:
        self._handle.flush()

    def fileno(self) -> int:
        return self._handle.fileno()

    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def close(self) -> None:
        self._handle.close()


def _adopt_watch_log() -> Path | None:
    """Send this process's stdout and stderr to the log its arming named.

    Called by the watcher when it takes its seat, which is the point at which a
    plain background process becomes the project's producer. Returns the path it
    adopted, or ``None`` when the arming named none — a service-armed watcher's
    output is already appended to that file by its unit, so it has nothing to
    adopt.

    The environment entry is removed on adoption so a watcher that starts
    anything of its own cannot hand the same log on to it. Both the file
    descriptor and the Python streams are redirected: the descriptors so a
    library writing unbuffered output, or the interpreter printing an uncaught
    traceback, still lands in the log, and the Python streams so each line
    carries the time it was written.
    """
    target = os.environ.pop(WATCH_LOG_ENV, "")
    if not target:
        return None
    log = _WatchLogStream(Path(target))
    sys.stdout = log
    sys.stderr = log
    log.adopt_descriptors((1, 2))
    return log.path


def watcher_ensure_line(project: str) -> str:
    """Return the command that starts or restarts a project's watcher service."""
    return f"reckon crew watch --ensure --project {shlex.quote(project)}"


def watch_cycle_line(project: str) -> str:
    """Return the command pair that takes a stale watcher onto current code.

    The ensure command alone cannot do it: a unit already active on an unchanged
    definition is reported rather than restarted, and a watcher armed as a plain
    process is not a unit at all. Releasing the seat first is what makes the
    arming take — ``watch --stop`` stops the registered watcher and clears its
    record, so the arming that follows finds no live seat to contend with and
    starts on the code on disk now.
    """
    return (
        f"reckon crew watch --stop --project {shlex.quote(project)} && "
        + watcher_ensure_line(project)
    )


def _watch_attach_line(project: str, *, session: str | None = None) -> str:
    """Return the follower one session arms to be woken about its own runs.

    A seat existing is not the same as this session hearing about it: the seat
    is project-global and wake delivery is session-local, so a caller
    dispatching against another session's seat is told a watcher is live while
    nothing reaches it. This is the command that closes that gap.

    The command's first token is the absolute path of the running reckon
    console script, because the shell that arms it need not carry the
    interpreter's bin directory on PATH.

    It is one bare command on purpose: filtering and buffering belong inside
    the follower, because a shell pipeline around it has three ways to swallow
    the ticker silently. An unbuffered stage withholds every line until the
    command exits, and this command does not exit. An unanchored pattern
    matches the summary field that trails each line, so it matches everything.
    And a trailing ``|| true`` turns the follower's own refusal into a silent
    success indistinguishable from a quiet fleet.

    It carries no state filter either. A filter that legitimately matches
    nothing produces an empty pane, which reads the same as a follower that
    never started -- and a reader watching a wave wants the starts and the
    working transitions, not only the landings. A state filter is worse than
    no filter even when it matches: it reports how a run stopped and hides how
    it recovered, which is the half of the story the reader is waiting for.
    """
    parts = [
        shlex.quote(_reckon_console_script()),
        "crew",
        "follow",
        "--project",
        shlex.quote(project),
    ]
    if session:
        parts += ["--session", shlex.quote(session)]
    return " ".join(parts)


from .follower_registration import (  # noqa: E402
    follower_state,
)


from .process_liveness import (  # noqa: E402
    process_alive,
    record_process_alive,
)


from .run_paths import (  # noqa: E402
    _read_watch_record,
    _utc_now,
    _write_watch_record,
    watch_lock_path,
    watch_stream_path,
)
