"""The session host: one supervisor of a session's crew followers.

Claude Code ends a monitor at thirty minutes, so a follower armed through the
Monitor primitive dies with it and every re-arm costs a turn. The session host
is the session's one monitor instead: it lives for as long as the Claude process
that started it, and it starts and restarts one ``crew follow`` per project and
session a dispatch asks it to.

Requests arrive one JSON object per line on a FIFO descriptor the plugin entry
point opens once and the host inherits, each naming a ``project`` and a
``session``. For every request the host runs ``reckon crew follow --project P
--session S`` with no ``--lifetime``. The follower's stdout is the host's, so a
ticker line reaches the pane exactly as the follower prints it; the host itself
writes only a landing row there, drawn in the pane's own columns for a run its
session dispatched and no live follower is left to draw, and a child's stderr
goes to a log on the shared home where a later session can read it.

A child is always the host's direct child, started with a parent-death signal
and with the host recorded as its owner, so it ends with the host or with the
silence that follows one. The host never exits on its own -- Claude Code would
not restart it -- and ends only when its owner is gone or when it is signalled,
in both of which it stops every child first.

The host loads its code once, when the session starts, and would otherwise keep
that image for the session's whole life -- days, while ``main`` moves. So a host
whose checkout's code has moved re-executes itself onto the current code at its
next idle tick: ``os.execve`` keeps the process (and therefore its pid and its
request descriptor), and the children it was running are carried across the
handover record so the replacement adopts and supervises them rather than
spawning a second follower beside each. A host with a child mid-start, or with
unread request bytes on its descriptor, defers to a later tick: the bytes are
already in this image's buffer and would be lost by an exec.

A child that exits with the settle status is one that found its session's work
drained and printed its idle line. It is not restarted on the backoff, but it
is re-armed as soon as its session owns work again -- a run published by an
admission, a resume, or a delivery whose review is still owed -- because that
run needs no request to the host to appear and nothing else would restart the
pane over it.

Where the record lives and where the session host resolves its owner are
overridable so a harness can drive this reader against a temporary tree:
``RECKON_SESSION_HOST_STATE_DIR`` for the record directory,
``RECKON_SESSION_HOST_LOG_DIR`` for the child-stderr directory, and
``RECKON_SESSION_HOST_POLL_SECONDS`` / ``RECKON_SESSION_HOST_BACKOFF`` for the
owner-check cadence and the first restart delay. The live-work view a settled
child is judged by is a constructor argument, so a test drives the host against
a stated fleet rather than a real one.
"""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reckon._store import cache_root, write_json_atomically
from reckon.crew import fleet_supervisor
from reckon.crew.obligation_snapshot import process_start_time
from reckon.crew.runs import (
    _FOLLOWER_OWNER_ENV,
    _format_follower_owner,
    _reckon_console_script,
    crew_home,
    follower_state,
    process_alive,
)
from reckon.crew.worker_behaviour import IMPLEMENT_ROLE

STATE_DIR_ENV = "RECKON_SESSION_HOST_STATE_DIR"
LOG_DIR_ENV = "RECKON_SESSION_HOST_LOG_DIR"
POLL_ENV = "RECKON_SESSION_HOST_POLL_SECONDS"
BACKOFF_ENV = "RECKON_SESSION_HOST_BACKOFF"

# The host advertises, in a child's environment, that it understands a settled
# child -- one that has printed its idle line and left because its session has
# no live work. A host already running when this protocol landed does not set
# the variable, so a child it starts keeps following rather than settling: an
# old host reads a settled child as a child that exited, and would restart it on
# the backoff, repeating the idle line for as long as the session stayed quiet.
SETTLE_ENV = "RECKON_SESSION_HOST_SETTLE"

# The exit status a child uses to report that it settled rather than failed. The
# host restarts a child that exits with anything else, so a settled pair is not
# sent back to the backoff and the pane does not repeat the idle line.
SETTLED_EXIT_CODE = 66

# The owner is re-checked this often while the host waits for a request. It is
# the same cadence a follower uses to notice its owner, so a session that ends
# takes its followers down within one tick of the session host noticing.
DEFAULT_POLL_SECONDS = 5.0

# The grace a child is given to stop on its own before it is killed, and the
# cadence at which the stop path re-reads it.
STOP_GRACE_SECONDS = 10.0
STOP_POLL_SECONDS = 0.1

# How long a child this host started may run before a missing follower
# registration for its pair means it is not delivering. A follower registers as
# it starts, so a child older than this with no registration is a process the
# dispatch check cannot see, and a request for its pair replaces it.
REGISTRATION_GRACE_SECONDS = 120.0

# The signal a child is sent when its parent -- this host -- dies, so a host
# killed without a chance to run its own stop path still takes its children.
PARENT_DEATH_SIGNAL = signal.SIGTERM
PR_SET_PDEATHSIG = 1

# The owner identity is encoded the same way a follower's owner is, so a child
# records this host as the process consuming its output. Both the variable name
# and the encoding are the follower's own, imported from ``runs`` so the two
# are the same bytes rather than two spellings that agree today.
RECORD_SUFFIX = ".json"

# The record a reloading host writes beside its census before it execs, and
# which its replacement reads to adopt the children it was supervising. It is
# separate from the census because it describes one handover, and a reader of
# the census must not see a half-finished exec as a state of the host. The
# suffix is deliberately not ``.json``: the census is every ``*.json`` record in
# the state directory, so a handover named that way would be read as one, and a
# record it does not describe is worse than no record.
RELOAD_SUFFIX = ".reload"

# Why a host stopped, recorded in its final census so a later reader can bound
# the gap between the owner ending and the last child stopping from disk alone.
_OWNER_ENDED_REASON = "owner ended"
_SIGNALLED_REASON = "signalled"
# The request descriptor reached end-of-file: its write end closed and the read
# can make no further progress. The entry point and ``crew host`` open the FIFO
# read-write, so this is only reached by a host handed a plain pipe, but the
# branch guards a closed descriptor from spinning the read loop.
_REQUEST_ENDED_REASON = "request stream ended"
# The entry point is finishing after the supervise loop returned. The supervisor
# stops with its own reason first, so this names the stop only in the guard's
# own path -- a supervise that raised before it could stop.
_EXITED_REASON = "host exited"
# The supervise loop left by raising rather than by a named break or a requested
# stop: an OSError from select or read, say. The exception still propagates; the
# reason exists so the final census bounds the end rather than leaving it null.
_FAILED_REASON = "host failed"

# A host is the only one for its owner pair. It holds an advisory lock naming
# the pair for as long as it runs, so a second host started for the same owner
# exits instead of reading the same FIFO beside the first, replacing the first
# host's census, and removing a FIFO the first host still reads.
OWNER_LOCK_SUFFIX = ".lock"
ALREADY_RUNNING_REASON = "another session host already serves this owner pair"
ALREADY_RUNNING_EXIT_CODE = 1


def _fifo_identity(path: Path | None) -> tuple[int, int] | None:
    """The device and inode a FIFO path names now, or None when it names none.

    A path is not its file: the FIFO this host was handed can be removed and
    another created at the same path while the host runs. Recording the
    identity at the start lets the stop path unlink only the file it was given.
    """
    if path is None:
        return None
    try:
        status = path.stat()
    except OSError:
        return None
    return (status.st_dev, status.st_ino)


def _state_dir(environ: Mapping[str, str] | None = None) -> Path:
    """The directory holding one record per live session host."""
    environ = os.environ if environ is None else environ
    override = environ.get(STATE_DIR_ENV)
    if override:
        return Path(override)
    return crew_home() / "session-hosts"


def _log_dir(environ: Mapping[str, str] | None = None) -> Path:
    """The directory holding a child's stderr, on the shared home.

    The explicit override wins; the default is resolved by the cache owner so
    the whole precedence — environment variable, then XDG cache home, then the
    user cache — lives in one place rather than being re-read here.
    """
    environ = os.environ if environ is None else environ
    override = environ.get(LOG_DIR_ENV)
    if override:
        return Path(override)
    return cache_root("session-host")


def _poll_seconds(environ: Mapping[str, str] | None = None) -> float:
    """How often the owner is re-checked, and the idle wait for a request."""
    environ = os.environ if environ is None else environ
    return _non_negative_float(environ.get(POLL_ENV), DEFAULT_POLL_SECONDS)


def _wait_readable(descriptors: Sequence[int], timeout: float) -> list[int]:
    """Return the descriptors ready to read, waiting at most ``timeout`` seconds.

    ``select.select`` builds an ``fd_set`` bounded by ``FD_SETSIZE`` (1024), so a
    descriptor numbered at or above that raises ``ValueError: filedescriptor out
    of range in select()`` instead of waiting. A session host lives as long as
    its coordinator session, and its request FIFO and wake pipe are opened after
    that session has already opened many descriptors, so their numbers reach
    past 1024 in a long-lived host. ``poll`` takes a list of descriptors and has
    no such bound, so it is the wait used here.

    Events are returned by descriptor alone: ``poll`` reports ``POLLHUP`` and
    ``POLLERR`` whether or not they were asked for, and every one of them is
    handed to the caller's read, which is where end-of-input and a broken
    descriptor are already decided.
    """
    poller = select.poll()
    for descriptor in descriptors:
        poller.register(descriptor, select.POLLIN)
    milliseconds = int(max(0.0, timeout) * 1000)
    return [descriptor for descriptor, _mask in poller.poll(milliseconds)]


def _initial_backoff(environ: Mapping[str, str] | None = None) -> float:
    """The delay before a child's first restart, before ``next_backoff`` grows it."""
    environ = os.environ if environ is None else environ
    return _non_negative_float(
        environ.get(BACKOFF_ENV), fleet_supervisor.FIRST_BACKOFF_SECONDS
    )


def _non_negative_float(raw: Any, default: float) -> float:
    """Parse a non-negative float from the environment, or the default."""
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value >= 0.0 else default


@dataclass
class _Child:
    """One follower the host runs, and the schedule that brings it back."""

    project: str
    session: str
    pid: int | None = None
    delay: float = fleet_supervisor.FIRST_BACKOFF_SECONDS
    next_attempt: float | None = None
    started_at: float | None = None
    # Set when the child left by settling rather than by failing. A settled
    # child is not restarted; the pair is re-armed by its next request.
    settled: bool = False
    # When that settle happened. A settled child keeps its place in the census
    # with no pid, so a reader of the board can name a session that holds no
    # work and say how long it has held none.
    settled_at: float | None = None
    # Set when a request for this pair arrived while its child was still
    # running -- a dispatch that published work the pane has not yet shown. A
    # child that settles with this set is re-armed at once, so the run the
    # request named is never left unwatched.
    wanted: bool = False
    # The run whose arrival re-armed this pair after it had settled. It is the
    # census's account of why a pane came back: a run published with no request
    # to the host -- an admission, a resume, a delivery still owing its review
    # -- is otherwise indistinguishable from a restart of a failed child.
    rearmed_for: str | None = None
    # Which reader re-armed the pair: the station's live-work reading or the
    # host's own classification. A settled pair judged by the station reads no
    # pointer, so ``rearmed_for`` cannot name a run there and the source is
    # what tells a reader of the census where the answer came from.
    live_work_source: str | None = None
    # Set when the request that asked for this pair passed the ownership guard
    # on the writing side. Only a mark travels from a request line into the
    # census, so a later host adopting its predecessor's record can tell the
    # owner's own pairs from a foreign one that host kept.
    owner_checked: bool = False
    # Set when this child was spawned since the last completed supervision tick.
    # A host with a child mid-start defers its own re-execution by one tick, so
    # the child is not replaced before it has been observed running once.
    starting: bool = False

    @property
    def key(self) -> tuple[str, str]:
        return (self.project, self.session)


def _child_entry(child: _Child) -> dict[str, Any]:
    """One child's census entry.

    The ownership mark is written only when it was earned, so an entry an older
    host reads keeps the shape it already carries and nothing records a pair as
    the owner's on no evidence.
    """
    entry: dict[str, Any] = {
        "project": child.project,
        "session": child.session,
        "pid": child.pid,
        "settled_at": child.settled_at,
        "rearmed_for": child.rearmed_for,
        "live_work_source": child.live_work_source,
    }
    if child.owner_checked:
        entry["owner_checked"] = True
    return entry


def _reload_child_entry(child: _Child) -> dict[str, Any]:
    """One child's supervision state, carried across a host's own exec.

    The census says a child exists; the handover says how to supervise it. The
    schedule fields live here rather than in the census because they describe
    this host's private bookkeeping, and the kernel start time is carried so a
    pid reused between the handover and the replacement's adoption is not
    mistaken for the child that was running.
    """
    return {
        "project": child.project,
        "session": child.session,
        "pid": child.pid,
        "pid_start": process_start_time(child.pid) if child.pid else "",
        "delay": child.delay,
        "next_attempt": child.next_attempt,
        "started_at": child.started_at,
        "settled": child.settled,
        "settled_at": child.settled_at,
        "wanted": child.wanted,
        "rearmed_for": child.rearmed_for,
        "owner_checked": child.owner_checked,
    }


def _child_from_reload_entry(entry: Mapping[str, Any]) -> _Child | None:
    """Rebuild one supervised child from a handover entry, or refuse it."""
    project = str(entry.get("project") or "")
    session = str(entry.get("session") or "")
    if not project or not session:
        return None
    pid = entry.get("pid")
    if pid is not None and not isinstance(pid, int):
        return None
    child = _Child(project=project, session=session, pid=pid)
    child.delay = float(entry.get("delay") or fleet_supervisor.FIRST_BACKOFF_SECONDS)
    for attribute in ("next_attempt", "started_at", "settled_at"):
        value = entry.get(attribute)
        if isinstance(value, (int, float)):
            setattr(child, attribute, float(value))
    child.settled = bool(entry.get("settled"))
    child.wanted = bool(entry.get("wanted"))
    child.owner_checked = entry.get("owner_checked") is True
    rearmed_for = entry.get("rearmed_for")
    child.rearmed_for = str(rearmed_for) if rearmed_for else None
    return child


class _HostReloader:
    """Replace this host with an image of the checkout's current code.

    The host runs from whatever image its session started it on; without a
    reload it keeps that image for the whole session while ``main`` moves. The
    reloader carries the identity it started on, compares it with the checkout's
    on each idle tick, and re-executes this process onto the current code when it
    differs. ``os.execve`` keeps the pid and every descriptor, so the request
    descriptor and the children (which are this pid's own children) survive; the
    host hands its child state over separately.

    The sequence that takes a moved checkout -- carry an identity, hold an
    image that will not import, materialise and prove it, then exec in place --
    is the standing service's, and it is not restated here:
    :class:`~reckon.crew.station.StationReloader` owns it and this class wraps
    one. Two things differ, and only these are local. A host reads the carried
    identity from the environment it hands its children, so a follower never
    inherits a claim about an image it is not running. And a host may run from a
    checkout outside Git, whose identity is a content stamp of the tree it
    imported rather than a commit to materialise.

    The identity is the package-and-scripts content id, the same one the
    followers and the station compare, so a commit that changes no file under
    ``reckon/`` or ``skills/`` reloads nothing.
    """

    def __init__(
        self,
        import_root: Path,
        *,
        environ: Mapping[str, str],
        note: Callable[[str], None] | None = None,
    ) -> None:
        # Imported here rather than at module scope: the follower commands
        # import this module, and the station imports them back, so a module
        # level import of the station would close a cycle.
        from reckon.crew import station_store
        from reckon.crew.station import StationReloader
        from reckon.crew_follow_commands import (
            _FOLLOWER_IMAGE_COMMIT_ENV,
            _FOLLOWER_IMAGE_PIN_ENV,
            _FOLLOWER_SOURCE_ROOT_ENV,
        )

        self.import_root = import_root
        # The station's reloader owns the carried identity, the materialised
        # image's pin and the root it watches. The node runtime root is the
        # boundary the station itself runs under, so a host and a station
        # materialise from one cache and neither can exec an image outside it.
        root, _source = station_store.runtime_root_source(environ=environ)
        # Where every reload decision is written. A host's standard error is
        # the stream its session reads as a monitor, so the host supplies a
        # sink that writes to its own log file instead of letting the station's
        # reloader print there. ``None`` keeps the station's own behaviour for a
        # reloader driven outside a host.
        self.note = note
        self._station = StationReloader(
            root if root is not None else import_root,
            note=note,
        )
        self.source_root = self._station.source_root
        # A reading is held only against the tree this process runs from: that
        # checkout's HEAD stats answer for a read about it, costing a stat pair
        # per tick rather than a git spawn. A host running from an image
        # differs here and names the checkout instead, so every read is
        # answered from the tree. The comparison is between the import root and
        # the watched root, which differ exactly when a reload has happened;
        # comparing the watched root with itself would always hold.
        self._held_reads = self._station.import_root == self.source_root
        # The carried claim belongs to the replacement image, not to the one
        # this host runs: removing it from the mapping the host hands its
        # children keeps a follower from recording an identity it is not
        # running. The station's reloader already removed the same names from
        # ``os.environ``; this covers the copy the children are given.
        for name in (
            _FOLLOWER_IMAGE_COMMIT_ENV,
            _FOLLOWER_IMAGE_PIN_ENV,
            _FOLLOWER_SOURCE_ROOT_ENV,
        ):
            environ.pop(name, None)

    @property
    def identity(self) -> str:
        """The identity of the image this host is running."""
        return self._station.identity

    def current(self) -> str:
        """The identity of the code the checkout holds now."""
        from reckon import checkout_trust

        package = self.source_root / "reckon"
        if self._held_reads:
            return checkout_trust.source_code_identity(package)
        return checkout_trust.source_code_identity(
            package, source_root=self.source_root
        )

    def due(self, current: str) -> bool:
        """Whether ``current`` names an image this host has not taken."""
        if re.fullmatch(r"[0-9a-f]{40}", current) is not None:
            return self._station._reload_owed(current)
        # A checkout outside Git is identified by its content stamp, which the
        # station's rule refuses because a station is always told a checkout. A
        # stamp that has moved is owed the way a moved commit is, and a held one
        # is released on the same proof clock.
        from reckon import checkout_trust

        if current in (checkout_trust.IDENTITY_UNKNOWN, self.identity):
            return False
        if current == self._station.deferred_identity:
            return time.monotonic() >= self._station._deferred_proof_at
        return True

    def use_note(self, sink: Callable[[str], None]) -> None:
        """Send this reloader's decisions to ``sink`` rather than the station's."""
        self.note = sink
        self._station.note = sink

    def defer(self, current: str, reason: str) -> None:
        """Hold an image back, naming why, until its proof is retried."""
        self._station.deferred_identity = current
        self._station._arm_deferred_proof()
        # A deferral is one of the reload decisions this node exists to keep off
        # the session's monitor, so it goes where the replacement's notes go.
        self._station.note_reload(
            f"deferred its reload: {reason}; keeping the current image"
        )

    def replace(self, current: str, environ: Mapping[str, str]) -> None:
        """Re-execute this process onto ``current``; returns only on failure."""
        if re.fullmatch(r"[0-9a-f]{40}", current) is not None:
            # A commit: the station's own materialise-prove-exec sequence.
            self._station._replace(current)
            return
        from reckon import checkout_trust
        from reckon.crew import dispatch_claims, follower_reload

        # A checkout outside Git is identified by its package content, so its
        # current image is the tree it was imported from: an exec onto it reads
        # the same content with no materialisation. Tracked edits are held back
        # for the same reason a station holds them: the identity names the
        # committed content, and an exec would run something else under it.
        dirty, detail = checkout_trust.tracked_reckon_tree_is_dirty(self.import_root)
        if dirty:
            self.defer(current, f"tracked files are modified against HEAD ({detail})")
            return
        imports, reason = checkout_trust.reckon_imports(self.import_root)
        # No image is materialised for a content identity, so no pin is closed.
        if not imports:
            self.defer(current, f"the new image does not import ({reason})")
            return
        environment = follower_reload.image_reexec_environment(
            self.import_root, None, None, environment=environ
        )
        # A dispatch this process is between claiming and launching would lose
        # its thread to the replacement, so the replacement waits it out first.
        dispatch_claims.wait_for_dispatches_in_flight()
        os.execve(  # noqa: S606 - replacement keeps this host's pid
            sys.executable,
            follower_reload.image_reexec_argv(self.import_root),
            environment,
        )


def parse_request(line: str) -> tuple[str, str, bool] | None:
    """Read one request line into its project, session and ownership mark, or None.

    A line the host cannot act on is skipped rather than ending the reader: the
    stream is shared with whatever the plugin later writes, and one malformed
    line must not take every follower down. The mark is the writing side's
    statement that the pair is the calling session's own; it is the only route
    by which a request line's ownership reaches the child entry the census
    writes, and a line without it names a pair nothing has vouched for.
    """
    text = line.strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, Mapping):
        return None
    project = str(payload.get("project") or "").strip()
    session = str(payload.get("session") or "").strip()
    if not project or not session:
        return None
    return project, session, payload.get("owner_checked") is True


def owner_alive(owner: Mapping[str, Any]) -> bool:
    """Whether the process named by a recorded owner identity still lives.

    Liveness is the pid *and* its kernel start time: a pid alone is reused, and
    a reused pid would keep a dead session's followers alive forever.
    """
    pid = owner.get("pid")
    start = owner.get("start_time")
    if not isinstance(pid, int) or pid <= 1:
        return False
    if process_alive(pid) is not True:
        return False
    return bool(start) and process_start_time(pid) == start


def live_census(environ: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """Every live host's census record, as each host wrote it.

    A record is the only place a session with nothing in flight is named: its
    follower has settled and its runs are all terminal, so no run pointer
    mentions it. The reader keeps a record only while the owner process it
    names still lives, and drops a host that has stopped -- a host that ended
    took its sessions with it, and its final census describes a fleet that is
    no longer there.

    A host describes itself from its own process table, so a record written by
    a host on this machine is read here as this machine's session. The record
    carries no host identity of its own, and one written elsewhere is filtered
    by the owner's pid and kernel start time rather than by a host name.
    """
    records: list[dict[str, Any]] = []
    try:
        paths = sorted(_state_dir(environ).glob(f"*{RECORD_SUFFIX}"))
    except OSError:
        return records
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, Mapping):
            continue
        if payload.get("stopped_at") is not None:
            continue
        owner = payload.get("owner")
        if not isinstance(owner, Mapping) or not owner_alive(owner):
            continue
        records.append(dict(payload))
    return records


def census_running_sessions(
    environ: Mapping[str, str] | None = None,
) -> set[str]:
    """Session ids a live host runs, as the sessions its owners carry.

    A host names its owner process, and the harness's own records name the
    session each process carries, so the pair of readings answers which
    sessions are running. Children are not consulted: a host whose pane has not
    yet been asked to follow a project names no child for it, and the session it
    serves is running all the same, which is the answer adoption needs before
    its follower is armed. A record left by a finished process names its session
    too, so the reading is bounded by the census's own liveness check rather
    than by the record's existence.
    """
    from reckon.crew import harness_sessions

    by_pid = harness_sessions.session_by_pid()
    running: set[str] = set()
    for record in live_census(environ):
        owner = record.get("owner")
        pid = owner.get("pid") if isinstance(owner, Mapping) else None
        if not isinstance(pid, int):
            continue
        session = by_pid.get(pid) or ""
        if session:
            running.add(session)
    return running


def host_owner(
    pid: int, environ: Mapping[str, str] | None = None
) -> Mapping[str, Any] | None:
    """The owner a session host named by ``pid`` records itself under, or None.

    A follower's registration names the process that armed it in ``parent_pid``.
    A host is usually that process, and which owner a host serves decides
    whether its follower is following this session's pane. One reader of the
    census records answers it, beside :func:`live_census`, so a caller that only
    needs a pid's owner does not walk the records with a spelling of its own.

    A record whose host has written its final census is skipped: a host that
    stopped took its children with it, so its owner no longer describes anything
    that could hold a pair.
    """
    try:
        paths = sorted(_state_dir(environ).glob(f"*{RECORD_SUFFIX}"))
    except OSError:
        return None
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, Mapping):
            continue
        if payload.get("stopped_at") is not None:
            continue
        if payload.get("pid") != pid:
            continue
        owner = payload.get("owner")
        return dict(owner) if isinstance(owner, Mapping) else None
    return None


def default_owner() -> dict[str, Any]:
    """Resolve the owner as the parent process, the way a follower does."""
    pid = os.getppid()
    return {"pid": pid, "start_time": process_start_time(pid) or ""}


def default_follower_argv() -> list[str]:
    """The command the host runs per request: this checkout's ``crew follow``."""
    return [_reckon_console_script(), "crew", "follow"]


def _fifo_path(owner: Mapping[str, Any]) -> Path | None:
    """The request FIFO the plugin entry point named for this host's owner.

    The entry point creates the FIFO under the node-local runtime root, named
    for the owner pid and its kernel start tick, and the host removes that same
    path when it stops. The composition is the dispatcher's own -- the module
    that resolves the path to ask this host for a follower -- and is called here
    so one spelling serves both, rather than two that agree only until one
    changes. The import is deferred to call time because ``dispatch`` reaches
    back into this module lazily, and a module-level import would close a cycle.
    """
    from reckon.crew.dispatch import _session_host_fifo_path

    pid = owner.get("pid")
    if not pid:
        return None
    start = owner.get("start_time") or "0"
    return _session_host_fifo_path((pid, start))


@dataclass(frozen=True)
class LiveWorkAnswer:
    """One settled pair's live-work answer, and which reader produced it.

    ``run_id`` names the run that brought a pair back when the answer came from
    the host's own classification. A station reading names the sessions that
    hold work but not the run behind them, so ``run_id`` is None there and
    ``source`` says where the answer came from.
    """

    run_id: str | None
    owed: bool
    source: str


LIVE_WORK_SOURCE_STATION = "station"
LIVE_WORK_SOURCE_CLASSIFIED = "classified"


def _station_live_work_verdict(project: str, session: str) -> bool | None:
    """The station's fresh live-work verdict for this project/session, or None.

    The station judges every project's live work once on its tick and records
    the answer as the live-work reading, so a session host can take this
    project's answer for free rather than repeating the classification -- which
    spawns git and reads review and budget records from shared storage -- on
    every tick of every host on the node.

    The store is opened through a read-only handle, because a host consulting
    the reading neither creates nor maintains the store. A missing store, an
    unreadable one, or a reading the station has stopped refreshing all answer
    ``None``: that is no reading, and the caller must reach its own conclusion
    rather than settle a pair on a station's silence.
    """
    import sqlite3

    from reckon.crew import station_store, station_subscriber

    try:
        root, _source = station_store.runtime_root_source()
    except Exception:  # noqa: BLE001 - an unresolvable root is no reading
        return None
    if root is None:
        return None
    database = Path(root) / station_store.DATABASE_NAME
    if not database.exists():
        return None
    key = f"{station_subscriber.LIVE_WORK_KEY}:{project}"
    # Read-only, with no writable fallback: a host only consults a reading the
    # station owns, so it must not create the store, take the station's writer
    # lock or leave a journal behind in it.
    try:
        connection = sqlite3.connect(
            f"{database.as_uri()}?mode=ro", uri=True, timeout=1.0
        )
    except sqlite3.Error:
        return None
    try:
        row = connection.execute(
            "SELECT value FROM station WHERE key = ?", (key,)
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    if row is None:
        return None
    try:
        payload = json.loads(str(row[0]))
    except (TypeError, ValueError):
        return None
    return station_subscriber.live_work_verdict_from_payload(payload, session=session)


def live_work_answer(project: str, session: str) -> LiveWorkAnswer:
    """Whether a settled pair owes a pane, and which reader answered.

    While the station's reading for this project is fresh the host answers from
    it and reads no pointer. When no fresh reading exists the host classifies
    as it always has, and ``source`` says so in the census.
    """
    reading = _station_live_work_verdict(project, session)
    if reading is not None:
        return LiveWorkAnswer(
            run_id=None, owed=reading, source=LIVE_WORK_SOURCE_STATION
        )
    return _classified_live_work(project, session)


def live_work_run(project: str, session: str) -> str | None:
    """The run that keeps this session's pane owed, or None when it owes none."""
    return live_work_answer(project, session).run_id


def _classified_live_work(project: str, session: str) -> LiveWorkAnswer:
    """The host's own judgement, asked of every live pointer as before.

    ``population_has_live_work`` is the one statement of which runs owe a pane
    -- anything that has not reached a terminal phase, and a delivered run
    whose review is not yet stored -- so the host cannot re-arm over work the
    pane would not show, nor stay idle over work it would.

    Naming the run is local to this module: the census records which run
    brought a pair back. An unreadable fleet is read as no work rather than as
    work, so a child stays settled and is asked again next tick; raising here
    would end the host and every child it runs.
    """
    from reckon.crew import runs as runs_module
    from reckon.crew import station_subscriber

    try:
        pointers = runs_module._list_live_records(project=project)
    except OSError:
        return LiveWorkAnswer(None, False, LIVE_WORK_SOURCE_CLASSIFIED)
    # The crew home is part of the key: a different home is a different fleet.
    key = (str(runs_module.crew_home()), project, session)
    signature = _owned_pointer_signature(pointers, session)
    now = time.monotonic()
    held = _LIVE_WORK_ANSWERS.get(key)
    if (
        held is not None
        and held[0] == signature
        and now - held[1] < LIVE_WORK_RECHECK_SECONDS
    ):
        return LiveWorkAnswer(held[2], held[2] is not None, LIVE_WORK_SOURCE_CLASSIFIED)
    answer = (
        _naming_run(pointers, session)
        if station_subscriber.population_has_live_work(pointers, session)
        else None
    )
    _LIVE_WORK_ANSWERS[key] = (signature, now, answer)
    return LiveWorkAnswer(answer, answer is not None, LIVE_WORK_SOURCE_CLASSIFIED)


# A settled pair is asked whether it owes a pane on every tick, and the answer
# classifies every live pointer in the project: git calls per run, review and
# budget reads, all on shared storage. Measured on 23 November, one session
# host asked it every five seconds and read 27 to 52 MB/s doing so. The answer
# is kept while the session's own pointers and the ownerless ones are unchanged,
# and asked again after this many seconds whatever they show, because a duty on
# a terminal run can move without its pointer moving.
LIVE_WORK_RECHECK_SECONDS = 30.0
_LIVE_WORK_ANSWERS: dict[tuple[str, str, str], tuple[str, float, str | None]] = {}


def _owned_pointer_signature(
    pointers: Sequence[Mapping[str, Any]], session: str
) -> str:
    """A digest of the pointers that can change this session's answer at once.

    Those are the session's own pointers and the ownerless ones, which keep
    every session's reading live. Another session's pointer cannot make this
    session owe a pane, so its frequent rewrites do not force a fresh answer.
    """
    relevant = [
        pointer
        for pointer in pointers
        if str(pointer.get("session") or "") in {"", str(session)}
    ]
    encoded = json.dumps(
        sorted(relevant, key=lambda pointer: str(pointer.get("run_id") or "")),
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _naming_run(pointers: Sequence[Mapping[str, Any]], session: str) -> str | None:
    """One run from the population that keeps the session owed.

    A run still in flight is named before a delivered one, because that is the
    work a reader expects to see brought back; a delivered run is named only
    when nothing is in flight, which is enough to say why the pane returned.
    A pointer owned by another session is not this session's work, and one that
    names no run is nothing to record.
    """
    from reckon.crew.node import _TERMINAL_RUN_PHASES

    delivered: list[str] = []
    for pointer in pointers:
        if not isinstance(pointer, Mapping):
            continue
        owner = str(pointer.get("session") or "")
        if owner and owner != session:
            continue
        run_id = str(pointer.get("run_id") or "")
        if not run_id:
            continue
        if str(pointer.get("phase") or "") not in _TERMINAL_RUN_PHASES:
            return run_id
        delivered.append(run_id)
    return delivered[-1] if delivered else None


# -- owed work the host announces ------------------------------------------
#
# A session hears of every event it owns that changes what it must do, whether
# or not the host holds a follower at that moment. Nothing else watches between
# dispatches: a run's own follower settles when its work drains, so a review
# stored afterwards, a promotion that lands, or a landing the automatic pass
# refused would otherwise reach only a reader who already knew to look. Each is
# one row on the host's stream, naming what happened and the action it asks for.
#
# Announcing is not a reload diagnostic: it is news the session must act on,
# which is what the monitor stream is for.

# A stored plan review of the session's own with findings nobody has answered.
OWED_REVIEW_KIND = "plan-review-findings"
# A run the session owns that has been promoted and landed.
OWED_PROMOTION_KIND = "run-promoted"
# A landing the automatic pass refused for one of the session's runs.
OWED_LANDING_REFUSED_KIND = "landing-refused"

# One project's review store can hold thousands of records, so a pass reads a
# bounded slice of the candidate projects rather than all of them, continuing
# where the previous pass stopped. Every project is reached within a few ticks
# and no tick stalls the host that writes the pane.
OWED_WORK_SCAN_SECONDS = 0.4

# A project's stored review records, keyed by project and by the store's own
# modification stamp: a store that has not moved answers from here, so a pass
# over an unchanged project lists no record. The whole list is kept rather than
# one session's slice, because the lifecycle derivation tells a superseded
# review from a live one by comparing it against every other review of the same
# plan.
_REVIEW_RECORDS: dict[tuple[str, str], tuple[Any, list[Any]]] = {}

# The landed-run directory's own modification stamp, per pair: a directory that
# has not moved holds no new row, so a pass over it costs one stat.
_LANDED_SCAN_STAMP: dict[tuple[str, str, str], tuple[int, float]] = {}


def _review_store_signature(project: str) -> Any:
    """A cheap identity for one project's review store, or ``None``.

    The staging directory's and the committed plan tree's modification times,
    read with two stats. ``None`` means the store could not be located, which
    makes the caller read it rather than answer from a cache it cannot check.
    """
    from reckon.crew import plan_review
    from reckon.crew import review as review_store

    try:
        root = review_store.review_store_root(None)
        return (str(root), plan_review._review_store_stamp(root, project))
    except Exception:  # noqa: BLE001 - an unknown store never answers from a cache
        return None


def _mounted_project_names() -> list[str]:
    """Every project a review the session owns could be stored under.

    A session's owed work is not derivable from the fleet: a plan review is
    stored after the run's pointer has gone, and a project with nothing live
    holds no pointer to scan. The mounted projects are the population a stored
    review can appear under, so they are what the scan reads.
    """
    try:
        from reckon import flight

        return sorted(str(project) for project in flight.mounted_project_docs())
    except Exception:  # noqa: BLE001 - an unreadable mount list is no projects
        return []


def _run_pointers(project: str, session: str) -> list[Mapping[str, Any]]:
    """This session's live pointers in one project."""
    from reckon.crew import runs as runs_module

    try:
        pointers = runs_module._list_live_records(project=project)
    except OSError:
        return []
    return [
        pointer for pointer in pointers if str(pointer.get("session") or "") == session
    ]


def _landing_row_text(
    project: str, session: str, record: Mapping[str, Any], *, run_id: str
) -> str:
    """One landed run drawn as the run's own state row, the way the pane draws it.

    A landing is not a sentence beside a run; it is that run's row reaching its
    final word. Rendering it through the pane's own renderer keeps the row's
    columns and words identical to the row the follower draws from a live
    transition, so a reader sees one kind of row whichever reader drew it.

    The counters are this session's own live figures, as every session-scoped
    row carries them. A landing whose figures cannot be read still draws: the
    row's subject is the run and its word, and withholding it would lose the
    only reader a session has between dispatches.
    """
    from reckon.crew import recovery_watch

    agent = record.get("agent")
    agent = agent if isinstance(agent, Mapping) else {}
    try:
        counts = recovery_watch._live_project_session_counts(project, session)
    except Exception:  # noqa: BLE001 - an unreadable fleet is no reason to hide a landing
        counts = {}
    event = {
        "project": project,
        "event": "transition",
        "observed_at": datetime.now(UTC).isoformat(),
        "run_id": run_id,
        "node": str(record.get("node") or ""),
        "session": session,
        "role": IMPLEMENT_ROLE,
        "backend": str(record.get("backend") or agent.get("backend") or ""),
        "lane": str(record.get("lane") or ""),
        "time_budget": str(record.get("time_budget") or ""),
        "model": str(agent.get("model") or ""),
        "effort": str(agent.get("effort") or ""),
        "alias": str(agent.get("alias") or ""),
        "from_state": "complete",
        "to_state": "recorded",
        "classification": None,
        "working": int(counts.get("working") or 0),
        "reviewing": int(counts.get("reviewing") or 0),
        "blocked": int(counts.get("blocked") or 0),
        "promotion_queued": int(counts.get("promotion_queued") or 0),
        "unpromoted": int(counts.get("unpromoted") or 0),
        "stuck": int(counts.get("stuck") or 0),
    }
    return recovery_watch.format_watch_transition(event)


def _landed_run_rows(
    project: str, session: str, *, since: float
) -> list[dict[str, Any]]:
    """One row per run of this session the ledger recorded as landed since ``since``.

    A promotion writes the run's durable row under the ledger's ``runs``
    directory, and the live pointer it came from is retired at the same time,
    so the pointer cannot be the source of this event. The whole ledger is not
    read either -- loading it costs seconds on a large project -- so the row
    files are listed through the ledger's own reader and only those written
    after ``since`` are parsed. A caller passes the moment it started watching,
    which is what makes an old landing the session already knows about silent
    while a new one is news.

    Only a run the session dispatched for implementation is this source's
    news. A review's promotion is not: the session neither dispatched it for
    implementation nor has anything to act on, and its effect on the pane is
    the reviewed run's own row, which the follower draws.
    """
    from reckon import ledger

    try:
        directory = ledger.ledger_path(project).parent / "runs"
        directory_stamp = directory.stat().st_mtime_ns
    except Exception:  # noqa: BLE001 - an unresolvable ledger announces nothing
        return []
    # A landing adds a file, which moves the directory's own stamp, so a pass
    # that finds it where the last one left it has no new row to read and skips
    # the listing entirely. Keyed by pair, because two sessions of one project
    # each need their own first read.
    cache_key = (str(crew_home()), str(project), str(session))
    if _LANDED_SCAN_STAMP.get(cache_key) == (directory_stamp, since):
        return []
    _LANDED_SCAN_STAMP[cache_key] = (directory_stamp, since)
    rows: list[dict[str, Any]] = []
    try:
        paths = ledger._run_files(project)
    except OSError:
        return []
    for path in paths:
        try:
            if path.stat().st_mtime <= since:
                continue
        except OSError:
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, Mapping):
            continue
        if str(record.get("session") or "") != session:
            continue
        if str(record.get("role") or IMPLEMENT_ROLE) != IMPLEMENT_ROLE:
            continue
        run_id = str(record.get("run_id") or path.stem)
        node = str(record.get("node") or "")
        plan = str(record.get("plan") or "")
        where = f" for {node}" if node else ""
        rows.append(
            {
                "kind": OWED_PROMOTION_KIND,
                "identity": f"{OWED_PROMOTION_KIND}:{project}:{run_id}",
                "run_id": run_id,
                "plan": plan,
                "pane_row": _landing_row_text(project, session, record, run_id=run_id),
                # The log names the run and its node; the pane row above is what
                # the session reads, and it is the run's own row.
                "line": f"[crew] run {run_id}{where} is promoted and landed",
            }
        )
    return rows


def _landing_refused_rows(project: str, session: str) -> list[dict[str, Any]]:
    """One row per refusal the duty derivation still holds against a run here.

    A refusal rides the live pointer the lander wrote it on, but the pointer
    alone does not say whether the refusal is still owed: the head it names must
    be the one the run carries now, a resume must not have replaced that head,
    and the primary branch must not already have taken it. Those are the
    derivation's own predicates, so they are called here rather than restated,
    and the row a session is sent to act on cannot disagree with the duty a
    coordinator reads about a refusal nothing is waiting for.

    The identity carries the refused head, so a later refusal of a different
    head on the same run is news of its own while a re-read of one refusal is
    not.
    """
    from reckon.crew import obligations as obligation_views
    from reckon.crew import recovery
    from reckon.crew.recovery_review_dispatch import supersedes_head

    now = obligation_views._utc_now()
    rows: list[dict[str, Any]] = []
    for pointer in _run_pointers(project, session):
        landing = pointer.get("admission_landing")
        if not isinstance(landing, Mapping) or landing.get("status") != "refused":
            continue
        guard = str(landing.get("guard") or "").strip()
        if not guard:
            continue
        run_id = str(pointer.get("run_id") or "")
        if not run_id:
            continue
        head, _tree = recovery._review_head_and_tree(pointer)
        if supersedes_head(pointer, head):
            continue
        if not recovery.same_revision(str(landing.get("head") or ""), head):
            continue
        if obligation_views._refused_head_is_landed(pointer, head, now=now):
            continue
        if obligation_views.landing_refusal_awaits_a_record(pointer, guard):
            continue
        remedy = str(landing.get("remedy") or "").strip()
        rows.append(
            {
                "kind": OWED_LANDING_REFUSED_KIND,
                "identity": (f"{OWED_LANDING_REFUSED_KIND}:{project}:{run_id}:{head}"),
                "run_id": run_id,
                "plan": str(pointer.get("plan") or ""),
                "line": (
                    f"[crew] landing refused for run {run_id}: {guard}"
                    f"{'; ' + remedy if remedy else ''}"
                ),
            }
        )
    return rows


def _review_records(project: str) -> list[Any]:
    """Every stored review record of one project, from a cache on the store's stamp.

    The whole list is kept rather than one session's slice: whether a review is
    still live depends on the reviews stored beside it, so a superseded record
    is told apart only with its siblings in hand.
    """
    from reckon.crew import plan_review

    cache_key = (str(crew_home()), str(project))
    signature = _review_store_signature(project)
    held = _REVIEW_RECORDS.get(cache_key)
    if held is not None and signature is not None and held[0] == signature:
        return held[1]
    try:
        records = plan_review.list_plan_reviews(project)
    except Exception:  # noqa: BLE001 - an unreadable store announces nothing
        return []
    if signature is not None:
        _REVIEW_RECORDS[cache_key] = (signature, records)
    return records


def _stored_review_rows(project: str, session: str) -> list[dict[str, Any]]:
    """One row per stored plan review of this session's a live reader still owes.

    The review's own ``session`` is the session that composed it, which is the
    one that owes the answers: a review stored by a review run this session
    dispatched is this session's to answer however the plan's ownership reads.

    Whether a record is still owed an answer is the lifecycle derivation's
    answer, not this reader's: a plan that has landed, or a review a later one
    of the same plan has superseded, is archive, and a session sent to answer it
    would spend its turn on work that has already passed. The derivation is
    asked through the predicate the lifecycle offers its live readers, with the
    plan's state and every stored record in hand, so this reader and the
    obligations view cannot disagree about which reviews are live.

    The row names the unanswered ids as well as their count, so the session can
    answer each without opening the store.
    """
    from reckon.crew import plan_review, review_lifecycle

    records = _review_records(project)
    if not records:
        return []
    plan_states: dict[str, Any] = {}
    rows: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, Mapping):
            continue
        if str(record.get("session") or "") != session:
            continue
        unanswered = plan_review.unanswered_findings(record)
        if not unanswered:
            continue
        plan_slug = str(record.get("plan_slug") or "")
        if plan_slug and plan_slug not in plan_states:
            plan_states[plan_slug] = review_lifecycle._plan_state(
                project, plan_slug, root=None
            )
        if not review_lifecycle.is_hot(
            record,
            plan_state=plan_states.get(plan_slug) if plan_slug else None,
            later_records=records,
        ):
            continue
        review_run = str(
            record.get("review_run_id")
            or record.get("run_id")
            or Path(str(record.get("review_path") or "")).stem
        )
        action = (
            plan_review.answer_invocation(project, plan_slug, unanswered[0])
            if plan_slug and unanswered
            else ""
        )
        count = len(unanswered)
        noun = "finding" if count == 1 else "findings"
        rows.append(
            {
                "kind": OWED_REVIEW_KIND,
                "identity": (
                    f"{OWED_REVIEW_KIND}:{project}:{review_run}:"
                    f"{','.join(sorted(unanswered))}"
                ),
                "review_run_id": review_run,
                "plan": plan_slug,
                "unanswered": count,
                "finding_ids": list(unanswered),
                "line": (
                    f"[crew] plan review {review_run} of {plan_slug} owes "
                    f"{count} unanswered {noun}: {', '.join(unanswered)}"
                    + (f"; answer one: {action}" if action else "")
                ),
            }
        )
    return rows


def owed_work_rows(
    project: str, session: str, *, since: float | None = None
) -> list[dict[str, Any]]:
    """Every event this session owns that changes what it must do, right now.

    Three sources, each read from the store that holds it: a stored plan review
    with unanswered findings, a run the ledger recorded as landed, and a landing
    the lander refused on a live pointer. The review store answers from a cache
    keyed on its own modification stamp, so an unchanged store costs two stats;
    the pointer reads are a handful of small records. ``since`` is the moment
    the caller began watching, and it bounds the landed-run source: without it
    no landing is news, because an old one is something the session knows.
    """
    rows = [
        *_stored_review_rows(project, session),
        *_landing_refused_rows(project, session),
    ]
    if since is not None:
        rows.extend(_landed_run_rows(project, session, since=since))
    return rows


def owed_work_is_owed(
    project: str, session: str, *, since: float | None = None
) -> bool:
    """Whether one of these events is outstanding for the pair.

    A pair that owns owed work owes a pane even when no run pointer says so: the
    events above are exactly the ones a session must read, and a settled pair
    that is not re-armed over them leaves the session unwatched.
    """
    try:
        return bool(owed_work_rows(project, session, since=since))
    except Exception:  # noqa: BLE001 - an unreadable scan is not a reason to hold forever
        return False


def _set_parent_death_signal(expected_parent: int) -> None:
    """Runs between fork and exec: arm the kernel parent-death signal.

    The signal fires when this child's parent thread dies, so a host killed
    outright still takes its children. The parent may already be gone by the
    time this runs -- the fork and the prctl are not one step -- so the parent
    is re-read afterwards and the child leaves at once if it has changed; a
    signal armed against a parent that is already dead would never fire.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl(PR_SET_PDEATHSIG, PARENT_DEATH_SIGNAL, 0, 0, 0)
    if os.getppid() != expected_parent:
        os._exit(1)


class SessionHost:
    """Supervises one follower per project and session for one owner session.

    Children are keyed by ``(project, session)``, so a second request for a pair
    already followed changes nothing. A child that exits while the owner lives
    is restarted on the schedule ``fleet_supervisor.next_backoff`` applies to a
    declared service, unless a live follower this host did not start holds the
    pair's registration -- a coordinator who armed one by hand is never
    contended with. A child already running is never stopped because another
    follower appeared.

    Only the owner's pairs are restarted: a pair the writing side's ownership
    guard marked, or one naming the session this host process serves. A child
    kept for another session is left to run until it exits, and dropped then,
    so a host that once served a foreign request stops duplicating the owning
    session's follower.
    """

    def __init__(
        self,
        *,
        owner: Mapping[str, Any] | None = None,
        follower_argv: Sequence[str] | None = None,
        environ: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], float] = time.time,
        live_view: Callable[[str, str], LiveWorkAnswer | str | None] | None = None,
        reloader: _HostReloader | None = None,
    ) -> None:
        self._environ = dict(os.environ if environ is None else environ)
        # The work a settled pair is re-armed over: given the project and
        # session, whether the pair owes a pane and which reader answered. A
        # harness states the fleet this way rather than by writing live pointers,
        # and may return a bare run id, which is read as a classified answer.
        self._live_view: Callable[[str, str], LiveWorkAnswer | str | None] = (
            live_work_answer if live_view is None else live_view
        )
        resolved = owner if owner is not None else default_owner()
        self._owner = {
            "pid": int(resolved.get("pid") or 0),
            "start_time": str(resolved.get("start_time") or ""),
        }
        self._follower_argv = list(
            follower_argv if follower_argv is not None else default_follower_argv()
        )
        self._clock = clock
        self._now = now
        self._children: dict[tuple[str, str], _Child] = {}
        # Whether the host holds no pair to follow. It is set by the start-up
        # scan and cleared when a child starts, so a reader can name a live
        # host with nothing to follow rather than inferring it from an empty
        # child list, which a host that has simply not been asked looks like too.
        self._waiting_for_dispatch = True
        # The owed-work identities already written to this session's stream. A
        # scan runs every tick, so it would otherwise repeat a stored review or
        # a landed run on every pass; the census carries them so a reloaded host
        # announces each event once rather than starting over.
        self._announced: set[str] = set()
        # When each running pair's follower registration was last checked, so a
        # tick checks a pair once per registration grace rather than every tick.
        self._registration_checked: dict[tuple[str, str], float] = {}
        # Where the bounded owed-work scan resumes: each pass visits a slice of
        # the candidate projects, so the next one starts where this one stopped.
        self._owed_scan_cursor = 0
        # The moment this host began watching, which bounds the landed-run
        # source: a landing from before it is one the session already knows.
        # Wall-clock, because it is compared with a file's modification time.
        self._watching_since = time.time()
        self._stopping = False
        self._stopped = False
        self._stopped_at: float | None = None
        self._stop_reason: str | None = None
        self._last_record: str | None = None
        self._stem = f"{self._owner['pid']}-{self._owner['start_time'] or '0'}"
        self._record_path = _state_dir(self._environ) / f"{self._stem}{RECORD_SUFFIX}"
        self._log_path = _log_dir(self._environ) / f"{self._stem}.log"
        # The predecessor's census, read before this host writes its own, names
        # the events it has already announced so a replacement does not repeat
        # them on the session's stream.
        previous = self._previous_record().get("announced")
        if isinstance(previous, Sequence):
            self._announced.update(
                str(identity) for identity in previous if str(identity)
            )
        self._fifo_path = _fifo_path(self._owner)
        # The FIFO this host was handed, by identity rather than by name, so
        # the stop path never removes a later session's FIFO from this path.
        self._fifo_identity = _fifo_identity(self._fifo_path)
        self._owner_lock: Any | None = None
        # None leaves the host on the image it started on, which is what a
        # harness driving one supervision tick wants. The entry point supplies
        # a reloader, and the handover it may have left is adopted before the
        # first tick so the children it was running keep being supervised.
        self._reloader = reloader
        # A reloader that keeps reload decisions moves them off this process's
        # standard error, which is the session's monitor stream, and onto the
        # host's own log file. Pointed at ``_append_log`` here, so a replacement
        # taken by ``maybe_reload`` writes its hold, deferral and re-exec lines
        # where a reader can find them rather than into the monitor.
        wire = getattr(reloader, "use_note", None)
        if callable(wire):
            wire(self._append_log)
        self._reload_count = 0
        self._handover_adopted = False
        self._handover_path = self._record_path.with_suffix(RELOAD_SUFFIX)

    def _append_log(self, line: str) -> None:
        """Append one diagnostic line to this host's log file.

        The pane's stdout carries only a landing row the host draws itself, and
        only a failure the session must act on reaches its stderr. Everything
        else a later reader might want -- reload decisions, routine supervision
        news, and a landing a live follower owns the row for -- lands here,
        beside the stderr a child writes, so it is one file to read.
        """
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._log_path, "a", encoding="utf-8") as sink:
                sink.write(f"{line}\n")
        except OSError:
            # A log that cannot be written must not take the host down: the
            # reload it describes still has to happen.
            pass

    # -- identity -----------------------------------------------------------

    @property
    def owner(self) -> dict[str, Any]:
        return dict(self._owner)

    @property
    def record_path(self) -> Path:
        return self._record_path

    # -- one host per owner pair -------------------------------------------

    def acquire_owner_lock(self) -> bool:
        """Take the advisory lock naming this host's owner pair.

        The lock file is named for the pair beside the census record, and it is
        held for as long as the host runs -- the descriptor is kept open, so the
        lock goes with this process. ``False`` means another host already holds
        the pair: a second host that went on would read the same FIFO beside the
        first, replace its census, and remove a FIFO that host is still reading.
        """
        path = self._record_path.with_suffix(OWNER_LOCK_SUFFIX)
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._owner_lock = handle
        return True

    def release_owner_lock(self) -> None:
        """Release the pair lock, if this host took it."""
        handle = self._owner_lock
        self._owner_lock = None
        if handle is None:
            return
        with contextlib.suppress(OSError):
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            handle.close()

    # -- record -------------------------------------------------------------

    def record(self) -> dict[str, Any]:
        """The census payload naming this host and every child it runs.

        A settled child is named too, with a null pid and the time it settled.
        It runs no follower, so it holds nothing, but it is the only record
        that its session is still attended: a host that dropped it would leave
        an idle coordinator invisible to every reader of the fleet.

        ``waiting_for_dispatch`` names a live host whose start-up scan found
        nothing to follow, which an empty child list cannot say on its own: a
        host that has simply not been asked yet has one too.
        """
        payload: dict[str, Any] = {
            "pid": os.getpid(),
            "owner": dict(self._owner),
            "children": [
                _child_entry(child)
                for child in sorted(self._children.values(), key=lambda c: c.key)
                if child.pid is not None or child.settled
            ],
            "waiting_for_dispatch": self._waiting_for_dispatch,
            "announced": sorted(self._announced),
            "updated_at": self._now(),
        }
        if self._reloader is not None:
            # The image this host runs and how many times it has replaced
            # itself: a census with a stale identity is how a reader sees a host
            # that never reloaded, which otherwise looks like one that did.
            payload["identity"] = self._reloader.identity
            payload["reload_count"] = self._reload_count
        if self._stopped:
            # The final census names when the host stopped and why, so a reader
            # can bound the gap between the owner ending and the last child
            # stopping without the stderr line the ending session took with it.
            payload["stopped_at"] = self._stopped_at
            payload["stop_reason"] = self._stop_reason
        return payload

    def _write_record(self, *, force: bool = False) -> None:
        """Write the census record, and only when it has changed.

        ``updated_at`` moves on every call, so it is excluded from the change
        comparison: the record is written when a child starts, exits or is
        stopped, which is the change a census cares about.
        """
        payload = self.record()
        comparable = json.dumps({k: v for k, v in payload.items() if k != "updated_at"})
        if not force and comparable == self._last_record:
            return
        self._last_record = comparable
        self._record_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomically(
            self._record_path, payload, fsync=False, create_parents=True
        )

    # -- request handling ---------------------------------------------------

    def handle(self, line: str) -> None:
        """Act on one request line: run a follower for its project and session."""
        parsed = parse_request(line)
        if parsed is None:
            return
        project, session, owner_checked = parsed
        existing = self._children.get((project, session))
        if (
            existing is not None
            and not existing.settled
            and self._child_is_not_delivering(existing)
        ):
            # The child is alive but its pair holds no follower registration,
            # so dispatch reads the session as unwatched and refuses while this
            # host reads the pair as followed: neither side can move. The child
            # is replaced, so the census and the registration agree again.
            self._append_log(
                f"[session-host] follower pid {existing.pid} for "
                f"{project}/{session} holds no registration; replacing it"
            )
            self._stop_child(existing)
            self._start_follower(project, session, owner_checked=owner_checked)
            return
        if existing is not None and not existing.settled:
            # A pair already followed changes nothing on a second request, but
            # the request is remembered: it names work a dispatch has just
            # published, and if this same child settles before that run is
            # delivered the pair must be re-armed rather than left idle.
            existing.wanted = True
            if owner_checked:
                existing.owner_checked = True
            return
        self._start_follower(project, session, owner_checked=owner_checked)

    def _registration_check_due(self, child: _Child, now: float) -> bool:
        """Whether a running child's registration is due a check on this tick."""
        key = (child.project, child.session)
        last = self._registration_checked.get(key)
        if last is not None and now - last < REGISTRATION_GRACE_SECONDS:
            return False
        self._registration_checked[key] = now
        return True

    def _child_is_not_delivering(self, child: _Child) -> bool:
        """Whether a running child's pair has lost its follower registration.

        Dispatch admits a run only while its session holds a live registration,
        so a child whose registration is gone delivers nothing anyone checks. A
        child younger than the registration grace is still starting, and one
        whose registration cannot be read is given the benefit of the doubt.
        """
        if child.pid is None:
            return False
        if child.started_at is not None and (
            self._clock() - child.started_at < REGISTRATION_GRACE_SECONDS
        ):
            return False
        try:
            state = follower_state(child.project, child.session)
        except Exception:  # noqa: BLE001 - an unreadable registry proves nothing
            return False
        return not state.get("registered")

    def _start_follower(
        self, project: str, session: str, *, owner_checked: bool
    ) -> None:
        """Run a follower for one pair, deferring to one this host did not start.

        The start-up scan adopts a pair through this same path, so an adopted
        follower and a requested one are indistinguishable in the census except
        for the mark, which the scan sets because it adopts only pairs the
        owner's own sessions name.
        """
        key = (project, session)
        existing = self._children.get(key)
        if existing is not None:
            del self._children[key]
        if self._session_has_its_own_host(session):
            # Another live host serves that session, so its runs belong in that
            # session's pane, not this one: following it here would deliver
            # every one of its rows to a coordinator that did not ask for them.
            self._write_record()
            return
        if self._foreign_live_follower(
            project, session, pid=None, owner_checked=owner_checked
        ):
            # A live follower this host did not start owns the pair -- a
            # coordinator armed one by hand. The pair is wanted but deferred:
            # record it with no pid and a retry due, so tick() starts this
            # host's own follower once that one exits. A Monitor-armed follower
            # ends at twenty-nine minutes, and without this the pair would go
            # unwatched until the next dispatch re-requested it.
            deferred = _Child(
                project=project, session=session, owner_checked=owner_checked
            )
            deferred.delay = _initial_backoff(self._environ)
            deferred.next_attempt = self._clock() + max(
                deferred.delay, _poll_seconds(self._environ)
            )
            self._children[key] = deferred
            self._write_record()
            return
        child = _Child(project=project, session=session, owner_checked=owner_checked)
        child.delay = _initial_backoff(self._environ)
        pid = self._spawn(child)
        if pid is None:
            return
        child.pid = pid
        child.started_at = self._clock()
        self._children[key] = child
        self._waiting_for_dispatch = False
        self._write_record()

    # -- replacing the image ------------------------------------------------

    def adopt_handover(self) -> None:
        """Adopt the children a predecessor image handed over, once.

        A replacement is the same process, so the children are still its direct
        children; what it lacks after an exec is the in-memory bookkeeping that
        says which pids it started and on what schedule to restart them. The
        handover carries exactly that. It is read only when it names the image
        this process is running, so a handover left by an exec that failed --
        the process still on its old image -- cannot adopt children under the
        wrong identity.

        A recorded pid is adopted only while it is still alive and still the
        process the handover named: a pid is reused, and a reused one would let
        the replacement supervise a stranger. A settled child has no pid and is
        adopted as it stands.
        """
        if self._handover_adopted:
            return
        self._handover_adopted = True
        payload = self._read_handover()
        if payload is None:
            return
        reloader = self._reloader
        if reloader is None or payload.get("identity") != reloader.identity:
            self._drop_handover()
            return
        count = payload.get("reload_count")
        if isinstance(count, int) and count >= 0:
            self._reload_count = count
        for entry in payload.get("children") or []:
            if not isinstance(entry, Mapping):
                continue
            child = _child_from_reload_entry(entry)
            if child is None:
                continue
            if child.pid is not None:
                if process_alive(child.pid) is not True:
                    continue
                if process_start_time(child.pid) != entry.get("pid_start"):
                    continue
                self._waiting_for_dispatch = False
            self._children[child.key] = child
        self._drop_handover()

    def _read_handover(self) -> Mapping[str, Any] | None:
        try:
            payload = json.loads(self._handover_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, Mapping):
            return None
        owner = payload.get("owner")
        if not isinstance(owner, Mapping) or not self._same_owner(owner):
            return None
        return payload

    def _write_handover(self, identity: str) -> None:
        """Record the child state the replacement image must adopt, then exec."""
        payload = {
            "owner": dict(self._owner),
            "identity": identity,
            "reload_count": self._reload_count + 1,
            "children": [
                _reload_child_entry(child) for child in self._children.values()
            ],
            "written_at": self._now(),
        }
        self._record_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomically(
            self._handover_path, payload, fsync=False, create_parents=True
        )
        # Publish the census as well, so a reader that cannot see the handover
        # still sees the children this host was running at the moment it left.
        self._write_record(force=True)

    def _drop_handover(self) -> None:
        with contextlib.suppress(OSError):
            self._handover_path.unlink(missing_ok=True)

    def _children_mid_start(self) -> bool:
        """Whether any child was spawned since the last completed tick."""
        return any(
            child.starting and not child.settled for child in self._children.values()
        )

    def maybe_reload(self) -> None:
        """Re-execute onto the checkout's current code when it has moved.

        Called at an idle tick, when nothing is waiting on the request
        descriptor and no child is mid-start. An exec that fails leaves this
        image running: the handover is withdrawn so the next replacement cannot
        adopt a state this one never reached, and the image is held for its
        retry instant rather than re-proved on every tick.
        """
        reloader = self._reloader
        if reloader is None or self._stopping:
            return
        try:
            current = reloader.current()
        except (OSError, RuntimeError):
            return
        if not reloader.due(current):
            return
        if self._children_mid_start():
            return
        self._write_handover(current)
        try:
            reloader.replace(current, self._environ)
        except (OSError, RuntimeError) as exc:
            self._drop_handover()
            reloader.defer(current, f"the replacement failed ({exc})")
        else:
            # The replacement returned without exec: it deferred the image
            # (a dirty tree, or one that does not import), so nothing handed
            # over is to be adopted and the record must not claim a reload.
            self._drop_handover()

    # -- start-up -----------------------------------------------------------

    def _pair_has_live_child(self, project: str, session: str) -> bool:
        """Whether a running follower already draws this pair's rows.

        A live child reads the run's own transition and draws its row, so the
        host must not draw the same landing beside it. A settled child, or none,
        is the gap. The pane is where a landing belongs; the host drawing it
        while a follower is live would put one event on a session's pane twice.
        """
        child = self._children.get((project, session))
        return child is not None and child.pid is not None and not child.settled

    def _announce_owed_work(self) -> None:
        """Write one row per owed event this session has not yet been told of.

        The host holds a follower over owed work, but a follower settles when
        the fleet drains, and the events this announces are the ones stored
        after that: a review's findings, a refused landing, and a landing the
        session's own implement run reached. So the host announces them itself.
        A landing is drawn as the run's own state row on the pane; every other
        event is news the pane has no row for, so it goes to the monitor stream.
        Each identity is kept on the census, so a tick that finds the same
        events again writes nothing.
        """
        sessions = [
            (session, mark)
            for session, mark in self._owned_sessions()
            if session and self._pair_is_owners(session, owner_checked=mark)
        ]
        if not sessions:
            return
        projects = self._projects_for_owed_scan()
        for project in projects:
            for session, _mark in sessions:
                try:
                    rows = owed_work_rows(project, session, since=self._watching_since)
                except Exception as exc:  # noqa: BLE001 - one pair's read costs one pass
                    self._append_log(
                        f"[session-host] owed-work scan failed for "
                        f"{project}/{session}: {exc}"
                    )
                    continue
                for row in rows:
                    identity = str(row.get("identity") or "")
                    if not identity or identity in self._announced:
                        continue
                    self._announced.add(identity)
                    line = str(row.get("line") or "")
                    pane_row = str(row.get("pane_row") or "")
                    if pane_row:
                        # A landing is the run's own row, so it belongs on the
                        # pane in the pane's own columns -- not beside it on the
                        # error stream. A live follower draws that row from the
                        # run's transition itself, so the host draws it only
                        # when none is running, which is the gap this pass fills.
                        if not self._pair_has_live_child(project, session):
                            sys.stdout.write(f"{pane_row}\n")
                            sys.stdout.flush()
                    elif line:
                        # Every other owed event is news the pane has no row
                        # for: the session's monitor stream is where a row it
                        # must act on belongs. The pane's stdout stays the
                        # children's, so a row never interleaves with a pane.
                        sys.stderr.write(f"{line}\n")
                        sys.stderr.flush()
                    self._append_log(f"[session-host] owed work: {line}")
                if rows and (project, session) not in self._children:
                    # A pair that owes an answer is owed a pane too, so the
                    # pass that finds the news also covers it. Adoption does
                    # the same on its own pass; either can arrive first.
                    self._start_follower(project, session, owner_checked=True)

    def _ask_live_view(self, project: str, session: str) -> LiveWorkAnswer:
        """The live-work answer for a pair, from the station or the classifier.

        The seam may return a :class:`LiveWorkAnswer` or a bare run id. A bare
        id is what a harness states to drive the host against a fleet; it
        carries no source, so it is read as a classified answer that named a run.
        """
        answer = self._live_view(project, session)
        if isinstance(answer, LiveWorkAnswer):
            resolved = answer
        else:
            resolved = LiveWorkAnswer(
                run_id=answer,
                owed=answer is not None,
                source=LIVE_WORK_SOURCE_CLASSIFIED,
            )
        if resolved.owed:
            return resolved
        # A pair can owe a pane on a stored review, a landed promotion or a
        # refused landing while no run pointer says so. Those are read even when
        # the station's fresh reading says the fleet is quiet: the station
        # judges live pointers, and the event that matters here has none.
        if owed_work_is_owed(project, session, since=self._watching_since):
            return LiveWorkAnswer(
                run_id=None, owed=True, source=LIVE_WORK_SOURCE_CLASSIFIED
            )
        return resolved

    def adopt_live_work(self) -> None:
        """Follow the live work this owner's sessions already own.

        A re-armed host has no request to start it -- a request only arrives
        with a dispatch -- so a session with live runs and no new dispatch
        showed an empty pane indefinitely. The host asks the judgement it
        already holds of whether a pair owes a pane, so a run it adopts is one
        the follower would not settle on.

        The sessions are this process's own and every earlier one the previous
        census names with the ownership mark. The mark is what tells the
        owner's own sessions apart from a foreign pair a host kept wrongly, so
        an unmarked entry is never adopted.
        """
        sessions = self._owned_sessions()
        if not sessions:
            return
        for project in self._projects_for_owed_scan():
            for session, marked in sessions:
                if not self._pair_is_owners(session, owner_checked=marked):
                    continue
                if (project, session) in self._children:
                    continue
                if not self._ask_live_view(project, session).owed:
                    continue
                self._start_follower(project, session, owner_checked=True)

    def _projects_for_owed_scan(self) -> Iterator[str]:
        """Yield this pass's candidate projects, resuming where the last stopped.

        One project's review store can hold thousands of records, so a pass
        visits projects until ``OWED_WORK_SCAN_SECONDS`` is spent and records
        where it stopped; the next pass, a tick later, continues from there. A
        pass visits at least one project, so no project is starved and no tick
        stalls behind the whole population.
        """
        projects = self._candidate_projects()
        if not projects:
            return
        start = self._owed_scan_cursor % len(projects)
        deadline = time.monotonic() + OWED_WORK_SCAN_SECONDS
        ordered = [
            projects[(start + offset) % len(projects)]
            for offset in range(len(projects))
        ]
        for visited, project in enumerate(ordered, start=1):
            if visited > 1 and time.monotonic() >= deadline:
                break
            # Recorded before the yield: a consumer that stops early leaves the
            # cursor just past the project it last read.
            self._owed_scan_cursor = (start + visited) % len(projects)
            yield project

    def _candidate_projects(self) -> list[str]:
        """Every project a pair might owe a pane in: live ones and mounted ones.

        A stored review, a landed promotion or a refused landing can outlive
        every pointer, so a project with work to announce may hold nothing the
        live scan can see. The mounted projects are the population such an event
        can appear under, and they are added to the live set rather than
        replacing it: a run may implement one project's plan from another
        checkout, and its pointer names the project it belongs to.
        """
        projects = self._live_projects()
        for project in _mounted_project_names():
            if project not in projects:
                projects.append(project)
        return projects

    def _live_projects(self) -> list[str]:
        """Every project that holds a run, with no judgement applied to a pair.

        This collects names only. Whether a pair owes a pane is asked of
        ``live_work_run`` -- the judgement the follower settles by, reached
        through the injected seam -- so the scan composes no terminal set of
        its own.

        A ``launch-failed`` pointer is the one exclusion, and it is not a
        phase judgement: that record says a worker was never spawned, so it
        names a queue placement rather than work a pane could show. Left in,
        it makes the pair live to every reader and adopts a follower over a
        run that has no process behind it, which admission is about to
        requeue.
        """
        from reckon.crew import runs as runs_module

        try:
            pointers = runs_module._list_live_records()
        except OSError:
            return []
        projects: set[str] = set()
        for pointer in pointers:
            if not isinstance(pointer, Mapping):
                continue
            project = str(pointer.get("project") or "")
            if project:
                projects.add(project)
        return sorted(projects)

    def _previous_record(self) -> Mapping[str, Any]:
        """The census this host's predecessor wrote, read before writing ours."""
        try:
            payload = json.loads(self._record_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return payload if isinstance(payload, Mapping) else {}

    def _session_has_its_own_host(self, session: str) -> bool:
        """Whether a live host other than this one serves ``session``.

        A host follows its own owner's sessions. A session whose own Claude
        process runs a live host is that host's to follow, however a request for
        it reached this one.
        """
        if not session or session == self._current_session():
            return False
        from reckon.crew.dispatch_watch import (
            _owning_session_host_fifo,
            _session_host_fifo_path,
        )

        owning = _owning_session_host_fifo(session)
        if owning is None:
            return False
        own = _session_host_fifo_path((self._owner["pid"], self._owner["start_time"]))
        return owning != own

    def _current_session(self) -> str:
        """The crew session this host process serves, or "" outside a harness."""
        from reckon.crew.dispatch_watch import _calling_session

        return _calling_session()

    def _pair_is_owners(self, session: str, *, owner_checked: bool) -> bool:
        """Whether this host may follow the pair on its owner's behalf.

        A pair is the owner's when the request that asked for it passed the
        ownership guard on the writing side, and the mark travelled with it, or
        when it names the session this host process itself serves. The mark is
        what keeps an earlier session of the same owner followed across a
        ``/clear``, which changes the session id but not the process; the
        current-session arm keeps a pair asked for by hand, which carries no
        mark, from being refused.
        """
        if owner_checked:
            return True
        current = self._current_session()
        # A host that cannot name its session can vouch for nothing it has no
        # mark for: it restarts only what the writing side's guard marked, and
        # never a child of unknown ownership.
        return bool(current) and session == current

    def _same_owner(self, owner: Mapping[str, Any]) -> bool:
        """Whether a recorded owner identity is the one this host serves."""
        return owner.get("pid") == self._owner["pid"] and str(
            owner.get("start_time") or ""
        ) == (self._owner["start_time"] or "")

    def _owned_sessions(self) -> list[tuple[str, bool]]:
        """This owner's current session and every earlier one it kept marked.

        Each session carries whether the predecessor's census marked it, so the
        one ownership rule answers for both: an earlier session is the owner's
        only because a request that passed the guard marked it.
        """
        current = self._current_session()
        sessions = [(current, False)] if current else []
        children = self._previous_record().get("children")
        if not isinstance(children, Sequence):
            return sessions
        for entry in children:
            if not isinstance(entry, Mapping) or entry.get("owner_checked") is not True:
                continue
            session = str(entry.get("session") or "")
            if session and all(session != known for known, _mark in sessions):
                sessions.append((session, True))
        return sessions

    def _foreign_live_follower(
        self,
        project: str,
        session: str,
        *,
        pid: int | None,
        owner_checked: bool = False,
    ) -> bool:
        """Whether a live follower this host may defer to holds the pair.

        A follower started by another owner's host is not following this
        session's pane, however live its registration reads: it prints to a
        pane its host was given for a different owner. So it does not hold the
        pair for this owner, and this host runs its own child. A follower this
        host started, or one armed by hand with no host parent, still holds it
        -- a coordinator who armed one by hand is never contended with.
        """
        try:
            state = follower_state(project, session)
        except (OSError, ValueError):
            return False
        if not state.get("live"):
            return False
        follower = state.get("follower", {})
        if follower.get("pid") == pid:
            return False
        parent_pid = follower.get("parent_pid")
        if isinstance(parent_pid, int) and parent_pid > 1:
            holder = host_owner(parent_pid, self._environ)
            if holder is not None and not self._same_owner(holder):
                return not self._pair_is_owners(session, owner_checked=owner_checked)
        return True

    def _spawn(self, child: _Child) -> int | None:
        """Fork one follower, inheriting this host's stdout and the death signal."""
        argv = [
            *self._follower_argv,
            "--project",
            child.project,
            "--session",
            child.session,
        ]
        environ = dict(self._environ)
        environ[_FOLLOWER_OWNER_ENV] = _format_follower_owner(
            (os.getpid(), process_start_time(os.getpid()) or "")
        )
        # Advertise that this host understands a settled child, so a follower
        # that finds its session's work drained prints its idle line and leaves
        # instead of waiting for the next producer. A host that does not set
        # this is one that would restart the child on the backoff.
        environ[SETTLE_ENV] = "1"
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        parent = os.getpid()
        try:
            with open(self._log_path, "ab") as sink:
                process = subprocess.Popen(
                    argv,
                    env=environ,
                    stdin=subprocess.DEVNULL,
                    stdout=None,
                    stderr=sink,
                    # The host runs single-threaded, so the fork-to-exec window
                    # this closes is not shared with another thread; the death
                    # signal can only be armed there.
                    preexec_fn=lambda: _set_parent_death_signal(parent),  # noqa: PLW1509
                )
        except OSError as exc:
            # One line, on standard error, naming the action: this is the
            # failure the session must read, and the noise rule leaves the
            # stream for exactly this.
            _log(
                f"cannot start the follower for {child.project}/{child.session} "
                f"({exc}); fix its follower command and check {self._log_path}"
            )
            return None
        child.starting = True
        return process.pid

    # -- supervision --------------------------------------------------------

    def tick(self) -> None:
        """Re-check every child once: restart the exited, re-arm the idle."""
        now = self._clock()
        for child in list(self._children.values()):
            if child.pid is not None:
                status = self._poll_exit(child)
                if status is not None:
                    if not self._pair_is_owners(
                        child.session, owner_checked=child.owner_checked
                    ):
                        # A host that once served a foreign request keeps its
                        # child for as long as it lives, restarting it on every
                        # backoff. The pair belongs to another owner's pane, so
                        # the exited child is dropped rather than restarted, and
                        # the next census omits it. A child still running is
                        # left alone: its exit is where this host lets go.
                        dropped = child.pid
                        del self._children[child.key]
                        self._append_log(
                            f"[session-host] dropped follower for "
                            f"{child.project}/{child.session} "
                            f"(pid {dropped}): not this owner's"
                        )
                        continue
                    if _settled_status(status):
                        # The child reached the end of its session's work: it
                        # printed its idle line and left. It is not restarted on
                        # the backoff, so the pane does not repeat that line.
                        child.pid = None
                        child.started_at = None
                        child.next_attempt = None
                        child.settled = True
                        child.settled_at = now
                        child.rearmed_for = None
                        child.live_work_source = None
                        if child.wanted:
                            # A dispatch asked for this pair while the settling
                            # child still ran, so the run it published is work
                            # the pane has not shown. Re-arm now; the fresh
                            # child delivers that run's rows.
                            child.settled = False
                            child.wanted = False
                            child.next_attempt = now
                    else:
                        ran = (
                            now - child.started_at
                            if child.started_at is not None
                            else 0.0
                        )
                        delay, following = fleet_supervisor.next_backoff(
                            child.delay, ran
                        )
                        child.delay = following
                        child.pid = None
                        child.started_at = None
                        child.next_attempt = now + delay
                elif self._registration_check_due(child, now) and (
                    self._child_is_not_delivering(child)
                ):
                    # The child runs but its pair holds no follower registration,
                    # so admission refuses every launch for the session while
                    # this host counts the pair as followed. A launch the
                    # admission service makes sends no follow request, so the
                    # host replaces the child itself and restarts it this tick.
                    self._append_log(
                        f"[session-host] follower pid {child.pid} for "
                        f"{child.project}/{child.session} holds no registration; "
                        "replacing it"
                    )
                    self._stop_child(child)
                    child.started_at = None
                    child.next_attempt = now
            if child.settled:
                # A settled pair is re-checked every tick, not only on the tick
                # it settled: a run published with no request to the host -- an
                # admission, a resume, a delivery still owing its review --
                # would otherwise leave the session unwatched until something
                # happened to ask again. A pair that owns nothing stays settled.
                answer = self._ask_live_view(child.project, child.session)
                if not answer.owed:
                    continue
                child.settled = False
                child.settled_at = None
                child.next_attempt = now
                child.rearmed_for = answer.run_id
                child.live_work_source = answer.source
            if child.pid is None and child.next_attempt is not None:
                if now < child.next_attempt:
                    continue
                child.next_attempt = None
                if self._session_has_its_own_host(child.session):
                    # The session's own host serves it now; a pair this host
                    # once took for it is dropped rather than restarted.
                    self._children.pop((child.project, child.session), None)
                    continue
                if self._foreign_live_follower(
                    child.project,
                    child.session,
                    pid=None,
                    owner_checked=child.owner_checked,
                ):
                    child.next_attempt = now + max(
                        child.delay, _poll_seconds(self._environ)
                    )
                    continue
                pid = self._spawn(child)
                if pid is None:
                    child.next_attempt = now + child.delay
                    continue
                child.pid = pid
                child.wanted = False
                child.started_at = now
                child.settled_at = None
                self._waiting_for_dispatch = False
        # Owed work is announced on every tick, child or no child: a waiting
        # host is the only reader a session has between dispatches, and the
        # events announced here are exactly the ones that arrive in that gap.
        self._announce_owed_work()
        self._write_record()

    def _poll_exit(self, child: _Child) -> int | None:
        """Collect a child that has exited, returning its wait status.

        ``None`` means the child still runs. A child whose status cannot be read
        -- it was reaped elsewhere, or a subreaper took it -- reports a plain
        exit, so it is restarted rather than mistaken for a settled one: only a
        child that actually exited with the settle code stops being restarted.
        """
        if child.pid is None:
            return None
        try:
            reaped, status = os.waitpid(child.pid, os.WNOHANG)
        except ChildProcessError:
            return 0
        if reaped != child.pid:
            return None
        return status

    def stop(self, reason: str) -> None:
        """Stop every child and wait for it, then write the final record.

        The guard is the performed-stop flag, not the request flag: a signal
        sets the request flag to end the read, and the stop path must still run
        afterwards. Guarding on the request flag made every signal-path stop a
        no-op, leaving child teardown resting on the parent-death signal alone.

        ``reason`` is required, and is why the host is stopping -- its owner
        ended, it was signalled, its request stream ended, its entry point is
        finishing, or its read loop failed -- so the final record always carries
        a non-null stop reason. A reason that is not a non-empty string is
        refused before any state changes, so a null or empty reason cannot reach
        the record. It, with the stop time, is carried in the final record. The
        time is taken here, at the start of the stop, so it reflects when the
        host noticed rather than when the last child happened to end.
        """
        if not isinstance(reason, str) or not reason:
            raise ValueError("a stop reason must be a non-empty string")
        if self._stopped:
            return
        self._remove_fifo()
        self._stopped = True
        self._stopped_at = self._now()
        self._stop_reason = reason
        for child in list(self._children.values()):
            self._stop_child(child)
        self._write_record(force=True)
        self.release_owner_lock()

    def _remove_fifo(self) -> None:
        """Remove the request FIFO this host was handed, if it is still there.

        An owner that ends and a signal both reach the stop path, so a session
        that ends leaves no stale FIFO in the runtime directory for a later
        session to inherit. Ownership is decided by identity, not by path: the
        FIFO this host was handed can be removed and another created at the same
        path while the host runs, and a later session's FIFO is not this host's
        to remove. A path that now names a different file is left alone.
        """
        if self._fifo_path is None or self._fifo_identity is None:
            return
        if _fifo_identity(self._fifo_path) != self._fifo_identity:
            return
        with contextlib.suppress(OSError):
            self._fifo_path.unlink(missing_ok=True)

    def _stop_child(self, child: _Child) -> None:
        """Signal one child by its recorded pid and wait for it to end."""
        pid = child.pid
        child.pid = None
        if pid is None:
            return
        _signal(pid, signal.SIGTERM)
        deadline = self._clock() + STOP_GRACE_SECONDS
        while process_alive(pid) is True:
            if self._clock() >= deadline:
                _signal(pid, signal.SIGKILL)
                break
            time.sleep(STOP_POLL_SECONDS)
        _reap(pid)

    def request_stop(self) -> None:
        """Ask the reader to end: used by a signal handler and by tests."""
        self._stopping = True

    def supervise(
        self, requests: Any, wake_read: int, first_request: str | None = None
    ) -> int:
        """Read request lines until the owner ends, a signal comes, or EOF.

        Each pass reads whatever request is waiting, re-checks the owner, and
        runs one supervision tick. The idle wait is the owner-check cadence, so
        a quiet session host still notices its owner's end within one tick; a
        request or a signal wakes it at once rather than at the tick.

        ``first_request`` is a line the caller already read off the descriptor
        before handing it over -- the plugin entry point reads exactly one line
        to decide its exec, then passes both that line and the still-open
        descriptor. It is handled through the same path as a line read here, so
        the two orders are indistinguishable; handling it before the loop keeps
        it ahead of whatever the descriptor delivers next.
        """
        # A host is re-armed by a monitor that expired, not by a request, so it
        # starts by following whatever its owner's sessions already own. The
        # scan reads the predecessor's census, so it runs before the write below
        # replaces it. A host that has just reloaded adopts the children its
        # previous image handed over before anything else, or it would start a
        # second follower beside each one still running.
        self.adopt_handover()
        self.adopt_live_work()
        if self._fifo_identity is None:
            # The FIFO can appear between the host being built and the read
            # starting, which is the moment it becomes this host's to remove.
            self._fifo_identity = _fifo_identity(self._fifo_path)
        self._write_record(force=True)
        if first_request:
            self.handle(first_request)
        descriptor = requests.fileno()
        # A FIFO can have more than one reader. The wait reports it readable when
        # bytes arrive, and another reader can take those bytes before this one
        # runs; a blocking read would then wait for input that has already gone
        # and the host would sit in it, deaf to a request and to a stop. The
        # descriptor is read raw and non-blocking for that reason.
        os.set_blocking(descriptor, False)
        buffer = b""
        reason: str | None = None
        try:
            while not self._stopping:
                # A child spawned during the previous pass has now been seen
                # through a whole pass, so it is no longer mid-start. One
                # spawned during this pass keeps the mark until the next pass,
                # which is what defers the reload past a child's first tick.
                for child in self._children.values():
                    if child.starting:
                        child.starting = False
                ready = _wait_readable(
                    [descriptor, wake_read], _poll_seconds(self._environ)
                )
                if wake_read in ready:
                    _drain(wake_read)
                    reason = _SIGNALLED_REASON
                    break
                if descriptor in ready:
                    # Read the descriptor raw rather than through a buffered
                    # reader: a ``readline`` on a text stream pulls the whole
                    # available chunk into the stream's own buffer, so requests
                    # arriving together are invisible to the wait after the
                    # first line and every later one waits for new input.
                    try:
                        chunk = os.read(descriptor, 65536)
                    except BlockingIOError:
                        # Another reader took the bytes the wait reported. Nothing
                        # is pending and nothing is lost, so this pass falls
                        # through to the owner check and the tick instead of
                        # waiting in a read it cannot leave.
                        chunk = None
                    if chunk == b"":
                        reason = _REQUEST_ENDED_REASON
                        break
                    if chunk:
                        buffer += chunk
                        while b"\n" in buffer:
                            raw, buffer = buffer.split(b"\n", 1)
                            self.handle(raw.decode("utf-8", errors="replace"))
                if not owner_alive(self._owner):
                    reason = _OWNER_ENDED_REASON
                    break
                self.tick()
                if not buffer:
                    # Idle only when nothing is waiting to be parsed: bytes
                    # already read into this image's buffer are lost by an exec.
                    self.maybe_reload()
        finally:
            # A named break sets its own reason; the loop condition seeing a
            # bare request_stop() with no wake-pipe write leaves it null with
            # ``_stopping`` set, and an exception escaping the loop leaves it
            # null with ``_stopping`` clear. Name each so the final record is
            # never null, and let the exception propagate afterwards.
            if reason is None:
                reason = _SIGNALLED_REASON if self._stopping else _FAILED_REASON
            self.stop(reason)
        return 0


def run(
    *,
    owner: Mapping[str, Any] | None = None,
    follower_argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    requests: Any | None = None,
    first_request: str | None = None,
) -> int:
    """Run one session host: install signal handlers, then read to its end.

    ``requests`` is a text-mode object the host reads request lines from -- by
    default this process's stdin, which the plugin points at the FIFO before it
    execs. A self-pipe is watched beside it so a signal ends the read at once
    rather than after the idle tick. ``first_request`` is a line the caller
    already read off that descriptor and passes in beside it.
    """
    environ = os.environ if environ is None else environ
    # The reloader reads and removes the carried image identity from the
    # environment, so the host and every child it starts hold the environment a
    # replacement would run with, without a claim about an image they are not on.
    held = dict(environ)
    reloader = _HostReloader(Path(__file__).resolve().parents[2], environ=held)
    host = SessionHost(
        owner=owner,
        follower_argv=follower_argv,
        environ=held,
        reloader=reloader,
    )
    if not host.acquire_owner_lock():
        # Say why on stderr and leave everything the first host owns in place:
        # its FIFO, its census and its children. A second host that went on
        # would read the same FIFO beside the first and remove it at its stop.
        _log(
            f"{ALREADY_RUNNING_REASON}; leaving owner "
            f"{host.owner['pid']}-{host.owner['start_time'] or '0'} to it"
        )
        return ALREADY_RUNNING_EXIT_CODE
    wake_read, wake_write = os.pipe()
    os.set_blocking(wake_read, False)
    os.set_blocking(wake_write, False)

    def _on_signal(_signum: int, _frame: Any) -> None:
        host.request_stop()
        with contextlib.suppress(OSError):
            os.write(wake_write, b"x")

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _on_signal)
    stream = requests if requests is not None else sys.stdin
    try:
        host.supervise(stream, wake_read, first_request=first_request)
    finally:
        # The supervisor stops with its own reason on every path it completes,
        # so this stop is a no-op guard; it names a reason anyway because the
        # stop reason is required, and because a supervise that raised before
        # its own stop would otherwise leave the record's reason null.
        host.stop(_EXITED_REASON)
        os.close(wake_read)
        os.close(wake_write)
    return 0


def _drain(descriptor: int) -> None:
    """Empty a non-blocking descriptor so its readable notify is cleared."""
    while True:
        try:
            if not os.read(descriptor, 4096):
                return
        except BlockingIOError:
            return
        except OSError:
            return


def _settled_status(status: int) -> bool:
    """Whether a wait status came from a child that settled rather than failed.

    A child killed by a signal decodes to a negative value and is never a
    settle; only the child's own exit with the settle code is. A status this
    Python cannot decode is read as an ordinary exit, so an unreadable one
    restarts the child rather than silently retiring the pair.
    """
    try:
        return os.waitstatus_to_exitcode(status) == SETTLED_EXIT_CODE
    except ValueError:
        return False


def _signal(pid: int, signum: int) -> None:
    """Signal one pid, ignoring a process that has already gone."""
    try:
        os.kill(pid, signum)
    except ProcessLookupError:
        return


def _reap(pid: int) -> None:
    """Collect a child that has exited, so it leaves no dead slot."""
    for _ in range(20):
        try:
            reaped, _status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return
        if reaped == pid:
            return
        time.sleep(STOP_POLL_SECONDS)


def _log(line: str) -> None:
    """Write one diagnostic line to stderr, never to the pane's stdout."""
    print(f"[session-host] {line}", file=sys.stderr, flush=True)
