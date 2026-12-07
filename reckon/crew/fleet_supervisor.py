"""The fleet allocation's batch step, carried in reckon.

A step started with ``srun`` ends when its login-side client does, so the batch
step is the only process tree on the fleet node that outlives every login node.
Anything that must survive a lost login node is started from here: the zellij
servers that hold the agent sessions, and the per-run supervisors that hold a
dispatched worker's parentage so its exit can be collected after its dispatcher
is gone.

The node has no ``/run/user/<uid>``, and a step cannot create one, so this makes
a private node-local runtime directory and every fleet process uses it for
``XDG_RUNTIME_DIR``: zellij's sockets and the agent harness's cross-session
sockets both live there.

Requests arrive one per line on a FIFO in that directory:

  ``session <name> [layout]``  start a zellij server for ``<name>`` unless one
                               is already running
  ``reload``                   re-execute this module in place, so a fix to it
                               takes effect without a new allocation; the
                               declared services are applied first, so a newly
                               named service starts and a removed one stops
  ``spawn <run-id> <spec>``    run the supervisor spec's argv as this batch
                               step's own detached child, and acknowledge it in
                               the spec's run directory
  ``stop``                     stop every declared service this reader started
                               and end the request loop, so nothing it started
                               outlives it
  ``promote``                  publish the fleet record and start declared
                               services when this reader began in standby

Each session start runs a fresh copy of this module (the ``start`` mode),
because the loop is long-lived and the starting logic is not: a fix to how a
session starts takes effect at the next start without a reload.

Where the fleet lives is published to ``record.json`` so the connection side can
resolve the job id rather than anyone remembering it. Both the record directory
(``$FLEET_STATE_DIR``, default ``~/.local/state/fleet``) and the private runtime
directory (``$FLEET_RUNTIME_DIR``, default ``/tmp/<uid>-fleet``) are overridable
so a harness can drive this reader against a temporary tree instead of the
machine's own state.

A user config file, ``<config home>/fleet/services.json``, may declare standing
services as service names mapped to argv lists, or mappings with ``argv``,
``fleet`` and optional positive integer ``memory_limit_bytes``. The limit is
RLIMIT_AS on each process, inherited across exec and fork; it is not an
aggregate child-tree memory bound. Each declared service is started
as this batch step's own-session child behind a lock in the runtime directory,
restarted with backoff when it exits, and stopped on reload by the pid recorded
for it; each one's output is appended to a bounded log under the state
directory. The config home follows ``$XDG_CONFIG_HOME`` when the environment
names one, so a harness can point the configuration at a temporary tree too.
"""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import resource
import select
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from collections.abc import (
    Callable,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
    Sequence,
)
from contextlib import contextmanager, redirect_stdout, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from reckon import served_code

from reckon import service
from reckon._store import _fsync_directory, write_json_atomically
from reckon.crew import follower_reload, oom_priority
from reckon.crew.host_lease import LEASE_RENEW_SECONDS, HostLease, local_host
from reckon.crew.routing import signal_worker
from reckon.node_exclusive_lock import exclusive_lock

RUNTIME_DIR_ENV = "FLEET_RUNTIME_DIR"
STATE_DIR_ENV = "FLEET_STATE_DIR"
DEFAULT_RUNTIME_SUFFIX = "-fleet"
DEFAULT_STATE_PARTS = (".local", "state", "fleet")

# A fleet is one whole-node allocation with its own supervisor, sessions,
# services and worker reservation. Projects with a fleet of their own are
# isolated from one another on separate nodes; every other project lives on
# the catch-all fleet, whose state sits at the state root so a reader that
# names no fleet finds it where the single fleet always was.
FLEET_NAME_ENV = "FLEET_NAME"
CATCH_ALL_FLEET = "fleet"
FLEETS_DIRECTORY_NAME = "fleets"
FLEETS_FILE_NAME = "fleets.json"

# Session scratch is disk-backed and private to its allocation and session.
# Memory-backed temporary files count against the allocation's memory limit.
SESSION_TMP_ROOT = Path("/tmp")  # noqa: S108 - node-local, never shared
SESSION_TMP_ROOT_ENV = "FLEET_SESSION_TMP_ROOT"
SESSION_TMP_INFIX = "-fleet-"

REQUEST_FIFO_NAME = "requests"
RECORD_NAME = "record.json"
# How long a service copy that outlived SIGKILL is left before a restart for
# new code is tried again.
STUCK_STOP_RETRY_SECONDS = 600.0
SPAWNED_RECORD_NAME = "spawned.json"
SUPERVISOR_STDERR_NAME = "supervisor.stderr.log"
START_LOG_NAME = "zellij-start.log"

START_MODE = "start"

# The request loop reads its FIFO with a bounded wait rather than a blocking
# read, so the sweep for exited children runs on its own interval instead of
# only when a request happens to arrive. Requests are rare and the loop's whole
# life is a read, so a child that exits while the FIFO is idle would otherwise
# stay defunct until the next request arrives. The interval is short enough that
# an exited child is collected within a second of its own exit, and it costs one
# wakeup per interval.
REQUEST_WAIT_SECONDS = 0.5
REQUEST_READ_BYTES = 65536

# The trust test behind a moved-checkout verdict loads every module in the
# package, so it is not something a loop that wakes twice a second can run on
# every pass. A pass compares the cheap code stamp only; the verdict is paid for
# when the stamp has moved, and never twice inside this interval. A checkout
# left dirty therefore costs one check per interval rather than one per pass,
# and the same stamp is asked about again after the interval: a tree whose dirt
# is discarded, or a verdict refused for a reason that has since passed, is
# adopted then. Giving up on a stamp after one refusal would hold a stale image
# for exactly as long as that stamp is the one on disk, which for a moved HEAD
# is until the next commit.
MOVE_CHECK_INTERVAL_SECONDS = 60.0

# A session created with ``--create-background`` applies its layout with no
# client's size to lay it out in, and zellij 0.45 sizes each tab from the
# client that created it rather than from the terminal a later client brings.
# The tabs that the background creation cannot fit are left broken, and the
# next client to attach to one panics the server. One client on a pty of a
# fixed size is enough to give every tab a size, so it is attached while the
# tabs are created and taken off again once they exist.
#
# Removable when zellij sizes each tab from the client that attaches to it
# rather than from the background client that created the session.
SIZED_CLIENT_COLUMNS = 200
SIZED_CLIENT_ROWS = 50
# A layout's tabs do not all appear at once: the recorded application on this
# machine created tab 1 at 02:51:58.781 and tab 3 at 02:52:01.869, roughly 1.5 s
# apart. Two equal reads one poll apart would therefore call a layout complete
# after its first tab, detach the client, and leave the remaining tabs applied
# with no client attached — the defect this sizing client exists to prevent. The
# tab list is held unchanged for a settle window longer than that spacing
# instead, and the whole wait is still bounded so a layout whose tabs never
# appear cannot hold the batch step's reader open.
TAB_POLL_SECONDS = 0.05
TAB_SETTLE_SECONDS = 2.5
TAB_WAIT_SECONDS = 30.0
DETACH_GRACE_SECONDS = 5.0

# Every zellij command this module runs is bounded. The batch step reads its
# requests one at a time, so a single zellij call that never returns stops every
# later session start on the node: measured on the fleet, a tab-name query
# against a session deleted while it was being sized slept for a day, and each
# session asked for afterwards timed out in fleet-attach. A query answers in
# well under a second, and a create returns once the server is up; past these
# bounds the call is abandoned and read as no answer.
ZELLIJ_QUERY_SECONDS = 10.0
ZELLIJ_CREATE_SECONDS = 60.0
# A whole session start: the create, the tab wait, one query past its deadline,
# and the client's detach, with room to spare. The request loop kills a start
# copy that outlives it, so one stuck start cannot hold the reader.
SESSION_START_SECONDS = 180.0

# A session name and a layout name both reach a process argument, and the layout
# name is used as a path under the zellij configuration directory. Both are
# restricted to a plain name, and nothing wider.
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")

# The submitting shell's environment is inherited by the batch step. An
# environment carrying these makes a descendant believe it is already inside a
# session: a zellij server refuses to create one, and an agent harness believes
# it is a child session, saves no transcript, and holds another session's
# sockets. The families are dropped so a variable added later is covered without
# this list being edited.
STRIPPED_PREFIXES = ("ZELLIJ", "CX_", "CLAUDE")

# Single variables an agent's tool shell or the batch step sets, none of which
# belongs in an interactive pane: GIT_EDITOR=true makes a `git commit` without
# -m accept the default message unseen, AI_AGENT tells every CLI in the pane an
# agent is driving, and SLURM sets ENVIRONMENT for a batch step.
STRIPPED_NAMES = (
    "AI_AGENT",
    "GIT_EDITOR",
    "COREPACK_ENABLE_AUTO_PIN",
    "NoDefaultCurrentDirectoryInExePath",
    "ENVIRONMENT",
)

# A ceiling on this user's task count, set as the batch step's soft
# RLIMIT_NPROC so every zellij server, pane and worker inherits it. A spawn
# loop anywhere on the node grows until memory runs out, slurmd stops
# answering, and SLURM fails the node with every session on it; at the ceiling
# the loop's fork fails first and a chain of waiting processes unwinds. A full
# fleet uses about 2,500 tasks.
NPROC_ENV = "FLEET_NPROC"
DEFAULT_NPROC = 6000

# The node sampler this batch step starts, found on PATH. It writes one line a
# minute to shared storage, which is the only record of a node's last minutes
# once SLURM has failed it. An empty value starts none.
HEALTH_SAMPLER_ENV = "FLEET_HEALTH_SAMPLER"
DEFAULT_HEALTH_SAMPLER = "fleet-health"

# A session resurrected after the fleet restarts on another node parks every
# pane at "Waiting to run" until someone presses Enter in it. Resurrecting with
# --force-run-commands runs each pane's recorded command instead, and a pane
# started through fleet-claude records its conversation id, so each resumes its
# own conversation. It reruns every recorded command, not only agent sessions,
# so a false value turns it off. A session created rather than resurrected is
# unaffected.
FORCE_RUN_ENV = "FLEET_FORCE_RUN_COMMANDS"
_OFF = frozenset({"0", "false", "no"})

# Services a user config declares, and the mode one copy of a service runs in.
# The variable the config directory resolves under takes its name from the base
# resolution in ``reckon.service``, so the two cannot drift apart.
CONFIG_HOME_ENV = service.XDG_CONFIG_HOME_ENV
CONFIG_DIRECTORY_NAME = "fleet"
SERVICES_FILE_NAME = "services.json"
SERVICE_MODE = "service"
SERVICE_LOG_DIRECTORY_NAME = "services"
SERVICE_LOCK_SUFFIX = ".lock"
SERVICE_PID_SUFFIX = ".pid"

# A declared service that exits is restarted after a delay that starts here and
# doubles to the cap. A run this long is steady, so the sequence starts over
# rather than waiting out a cap the service earned long ago.
FIRST_BACKOFF_SECONDS = 5.0
BACKOFF_CAP_SECONDS = 300.0
STEADY_RUN_SECONDS = 600.0

# The supervision tick notices an exited service and starts what its backoff has
# come due. A long tick is the service itself working, never a reason to act:
# the consuming project measured a cold catch-up tick of 862 s, and a service is
# restarted only when it exits, never on a liveness timeout.
SUPERVISION_TICK_SECONDS = 1.0
SERVICE_STOP_GRACE_SECONDS = 10.0
SERVICE_POLL_SECONDS = 0.1

# The log lives on the shared filesystem so it survives the node. It is bounded
# rather than left to grow: past the limit the oldest bytes are dropped and the
# newest kept, cut at a line boundary, so a later reader still has the last ticks.
SERVICE_LOG_LIMIT_BYTES = 8 * 1024 * 1024
SERVICE_LOG_KEEP_BYTES = 4 * 1024 * 1024

ALERTS_NAME = "alerts.log"
NOTICE_NAME = "notice"


def __getattr__(name: str) -> Any:
    """Re-export the shared whole-file digest without importing it at module scope.

    ``reckon.project_state`` reaches this module transitively through
    ``sprint_liveness`` while it is still initialising, so a module-level import
    from it would close an import cycle and make several reckon modules depend
    on which one an interpreter reaches first. The digest stays project_state's
    single implementation; this resolves the re-export on first attribute access.
    """
    if name == "_sha256_path":
        from reckon.project_state import _sha256_path

        return _sha256_path
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _utc_now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _short_hostname(name: str | None = None) -> str:
    """This host's short name, or the short form of a name given to it.

    The fleet record publishes a short hostname and the decision that compares a
    producer's host to it needs to shorten the other side the same way, so the
    one spelling of the split lives here rather than in each caller.
    """
    return (socket.gethostname() if name is None else str(name)).split(".")[0]


def log(message: str, *, file: Any = None) -> None:
    print(f"[{_utc_now()}] {message}", file=file, flush=True)


def resolved_environment(repository: Path) -> Path:
    """The shared environment a checkout or provisioned tree resolves to."""
    return (repository / ".venv").resolve()


def environment_interpreters(repository: Path) -> tuple[Path, ...]:
    """Resolve interpreter aliases to their regular files, including external ones.

    Resolve afresh on every call: an environment manager can install another
    interpreter or replace an alias between health samples. Configuration
    helpers such as python-config are not interpreter entry points.
    """
    binaries = resolved_environment(repository) / "bin"
    targets = set()
    try:
        aliases = list(binaries.iterdir())
    except FileNotFoundError:
        return ()
    for alias in aliases:
        if not re.fullmatch(r"(?:pythonw?|pypy)(?:\d+(?:\.\d+)*)?[dt]?", alias.name):
            continue
        try:
            target = alias.resolve(strict=True)
            if stat.S_ISREG(target.stat().st_mode):
                targets.add(target)
        except FileNotFoundError:
            continue
    return tuple(sorted(targets))


def check_environment_interpreters(
    repositories: Iterable[Path], *, report: Callable[[str], None] | None = None
) -> int:
    """Remove every write bit and return the count still writable after repair.

    A refused repair stays in the count and is logged, so zero means the check
    observed read-only files. Resolution errors propagate rather than reporting
    an unchecked environment as healthy.
    """
    report = log if report is None else report
    writable = 0
    targets = {
        target for repo in repositories for target in environment_interpreters(repo)
    }
    for target in sorted(targets):
        mode = target.stat().st_mode
        if not mode & 0o222:
            continue
        try:
            target.chmod(stat.S_IMODE(mode) & ~0o222)
        except OSError as exc:
            report(f"interpreter permission repair failed: {target}: {exc}")
        if target.stat().st_mode & 0o222:
            writable += 1
        else:
            report(f"interpreter made read-only: {target}")
    return writable


def sample_interpreter_permissions() -> int:
    """Check the registered checkouts and emit one health-series reading."""
    from reckon.flight import FlightConfigError, mounted_project_docs

    def report(message: str) -> None:
        log(message, file=sys.stderr)

    try:
        remaining = check_environment_interpreters(
            (docs.parent for docs in mounted_project_docs().values()), report=report
        )
    except (OSError, ValueError, RuntimeError, FlightConfigError) as exc:
        report(f"interpreter permission check failed: {exc}")
        return 1
    print(remaining, flush=True)
    return 0


NODE_DISK_RECORD = "node-disk.json"
NODE_DISK_ROOT_ENV = "FLEET_NODE_TMP_ROOT"
# The sampler exports its own pid here, so the reading it publishes names the
# process that published it and a stale reading can be attributed to one.
NODE_DISK_SAMPLER_PID_ENV = "FLEET_HEALTH_SAMPLER_PID"
DEFAULT_NODE_DISK_RESERVE_BYTES = 8 * 1024**3
DEFAULT_NODE_DISK_SAMPLE_MAX_AGE_SECONDS = 180


def node_disk_reserve_bytes(config: Mapping[str, Any] | None = None) -> int:
    """The fleet's local disk reserve, resolved from flight settings."""
    if config is None:
        from reckon import flight

        config = flight.resolve().config
    return int(
        config.get("worktree", {}).get(
            "node_tmp_reserve_bytes", DEFAULT_NODE_DISK_RESERVE_BYTES
        )
    )


def node_disk_sample_max_age_seconds(config: Mapping[str, Any] | None = None) -> int:
    """The age limit for a published reading, defaulting to three minute samples."""
    if config is None:
        from reckon import flight

        config = flight.resolve().config
    return int(
        config.get("worktree", {}).get(
            "node_tmp_sample_max_age_seconds", DEFAULT_NODE_DISK_SAMPLE_MAX_AGE_SECONDS
        )
    )


class NodeDiskSampleError(ValueError):
    """A known fleet has no usable current disk reading.

    A stale reading carries the age it read at and the sampler process that
    published it, because the row raised for it is the only place a reader can
    learn which process stopped publishing.
    """

    def __init__(
        self,
        state: str,
        reason: str,
        *,
        age_seconds: float = 0,
        sampler_pid: int | None = None,
    ):
        super().__init__(reason)
        self.kind = f"node-disk-{state}"
        self.age_seconds = age_seconds
        self.sampler_pid = sampler_pid


def node_disk_reading_obligation(error: NodeDiskSampleError) -> dict[str, Any]:
    """Keep an unavailable reading distinct from a measured low-space condition."""
    sampler = (
        "sampler process unrecorded"
        if error.sampler_pid is None
        else f"sampler pid {error.sampler_pid}"
    )
    return {
        "kind": error.kind,
        "run_id": "",
        "service": "fleet-health",
        "age_seconds": int(error.age_seconds),
        "reason": (
            f"{error}. Service fleet-health ({sampler}) owes the published disk sample"
        ),
        "next_command": "Restore current disk publication from service fleet-health",
    }


def node_disk_largest_entries(mount: Path) -> tuple[list[dict[str, Any]], bool]:
    """Bound a same-filesystem census and retain its largest entries by owner.

    A partial or refused census stays labelled incomplete; it never becomes a
    claim that a directory contains zero bytes. Symlinks are not followed.
    """
    import pwd

    complete = False
    try:
        result = subprocess.run(
            ["du", "-a", "-x", "-B1", "--max-depth=1", "--", str(mount)],
            capture_output=True,
            timeout=5,
            check=False,
        )
        output = result.stdout
        complete = result.returncode == 0
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or b""
    except OSError:
        return [], False
    entries = []
    for line in os.fsdecode(output).splitlines():
        size, separator, name = line.partition("\t")
        path = Path(name)
        if not separator or not size.isdigit() or path == mount or path.parent != mount:
            continue
        try:
            uid = path.lstat().st_uid
            try:
                owner = pwd.getpwuid(uid).pw_name
            except KeyError:
                owner = str(uid)
        except OSError:
            complete = False
            continue
        entries.append({"path": name, "bytes": int(size), "uid": uid, "owner": owner})
    return sorted(entries, key=lambda entry: (-entry["bytes"], entry["path"]))[
        :5
    ], complete


def node_disk_snapshot(mount: Path, *, reserve_bytes: int) -> dict[str, Any]:
    """Read this mount's usable bytes and inodes, including reserved blocks."""
    mount = mount.resolve()
    stats = os.statvfs(mount)
    block = stats.f_frsize or stats.f_bsize
    free = stats.f_bavail * block
    under_reserve = free < reserve_bytes
    entries, complete = (
        node_disk_largest_entries(mount) if under_reserve else ([], True)
    )
    sample = {
        "utc": datetime.now(UTC).isoformat(),
        "mount": str(mount),
        "total_bytes": stats.f_blocks * block,
        "used_bytes": (stats.f_blocks - stats.f_bfree) * block,
        "free_bytes": free,
        "free_inodes": stats.f_favail,
        "reserve_bytes": reserve_bytes,
        "under_reserve": under_reserve,
        "largest_entries": entries,
        "entries_complete": complete,
        "node": socket.gethostname().split(".")[0],
        "job_id": os.environ.get("SLURM_JOB_ID", ""),
    }
    sampler_pid = _published_sampler_pid(os.environ)
    if sampler_pid is not None:
        sample["sampler_pid"] = sampler_pid
    return sample


def _published_sampler_pid(environ: Mapping[str, str] | None = None) -> int | None:
    """The sampler process that publishes readings, when it named itself."""
    environ = os.environ if environ is None else environ
    raw = str(environ.get(NODE_DISK_SAMPLER_PID_ENV) or "").strip()
    if not raw.isdigit():
        return None
    return int(raw)


def node_disk_pressure(
    sample: Mapping[str, Any], *, label: str = "Fleet"
) -> dict[str, Any] | None:
    """One pressure obligation shared by admission and both obligation readers.

    ``label`` names the role of the node the reading came from, so a reading
    published by a reservation's own sampler is reported against the reservation
    node rather than as if the fleet node had run out of space.
    """
    if not sample.get("under_reserve"):
        return None
    largest = (
        "; ".join(
            f"{entry['path']} ({entry['owner']}, {entry['bytes']} bytes)"
            for entry in sample.get("largest_entries", [])
        )
        or "unavailable"
    )
    qualifier = "" if sample.get("entries_complete") else " (census incomplete)"
    scratch = sample.get("crew_scratch", {})
    scratch_groups: dict[str, list[str]] = {
        "live": [],
        "unowned": [],
        "held": [],
        "unreadable": [],
    }
    for entry in scratch.get("entries", []):
        if entry.get("removed"):
            continue
        withheld = entry.get("withheld", "")
        if "live pointer" in withheld:
            group = "live"
        elif "held by process" in withheld:
            group = "held"
        elif "unreadable" in withheld or "not a real directory" in withheld:
            group = "unreadable"
        else:
            group = "unowned"
        scratch_groups[group].append(entry["path"])
    scratch_detail = "".join(
        f"; {group} crew scratch: {', '.join(paths)}"
        for group, paths in scratch_groups.items()
        if paths
    )
    if scratch.get("error") or scratch.get("withheld"):
        scratch_detail += f"; crew scratch census unavailable: {scratch.get('error') or scratch['withheld']}"
    stale_live_entries = scratch.get("stale_live_entries", [])
    for entry in stale_live_entries:
        scratch_detail += (
            f"; stale scratch retained for live run {entry['run_id']} "
            f"(owner {entry['project']}/{entry['session']}): {entry['path']} "
            f"({entry['bytes']} bytes, {entry['inactivity_seconds']:.0f} seconds inactive)"
        )
    if scratch.get("live_entries_complete") is False:
        scratch_detail += "; live-run scratch census incomplete"
    if scratch.get("entries_complete") is False:
        scratch_detail += "; crew scratch census incomplete"
    return {
        "kind": "node-disk-reserve",
        "run_id": "",
        "age_seconds": 0,
        "reason": (
            f"{label} node {sample['node']} mount {sample['mount']} has "
            f"{sample['free_bytes']} free bytes below its {sample['reserve_bytes']} "
            f"byte reserve. Largest entries by owner{qualifier}: {largest}{scratch_detail}"
        ),
        "next_command": "Review the named entries with their owners and free local disk space",
        "disk": dict(sample),
        "stale_live_scratch": stale_live_entries,
    }


def reclaim_unowned_scratch(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Durably journal removal intents and reconcile interrupted operations.

    A pending receipt survives even a partial audit-log write. Deletion starts
    only after both that receipt and the intent log row are flushed to disk;
    completion retires the pending receipt only after its log row is durable.
    """
    from reckon import flight
    from reckon.crew.dispatch_launch import worker_scratch_root
    from reckon.crew.gc import garbage_collect_orphan_scratch
    from reckon.crew.node import CrewError

    grace = flight.resolve().config["session_scratch"]["orphan_grace_seconds"]
    directory = state_directory(environ)
    path = directory / "scratch-removals.jsonl"
    pending = directory / "scratch-removal-intents" / _short_hostname()
    reconciled: list[dict[str, Any]] = []

    def append(row: dict[str, Any]) -> None:
        # Separate an interrupted partial write from the next complete row.
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        prefix = b""
        if size:
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                prefix = b"\n"
        payload = prefix + (json.dumps(row, sort_keys=True) + "\n").encode()
        if stream.write(payload) != len(payload):
            raise OSError("short scratch audit write")
        stream.flush()
        os.fsync(stream.fileno())
        _fsync_directory(directory)

    def record(entry: dict[str, Any]) -> None:
        identity = str(entry.get("removal_id") or "")
        if re.fullmatch(r"[a-f0-9]{32}", identity) is None:
            raise ValueError("scratch removal intent has no valid identity")
        receipt = pending / f"{identity}.json"
        row = {**entry, "utc": datetime.now(UTC).isoformat(), "node": _short_hostname()}
        if row["state"] == "intent":
            write_json_atomically(receipt, row, fsync_directory=True)
        append(row)
        if row["state"] != "intent":
            receipt.unlink()
            _fsync_directory(pending)
        log(
            f"crew scratch removal {row['state']}: {json.dumps(row, sort_keys=True)}",
            file=sys.stderr,
        )

    def read_intent(receipt: Path) -> dict[str, Any]:
        if receipt.is_symlink():
            raise ValueError("scratch removal intent is a symlink")
        row = json.loads(receipt.read_text())
        required = {"path", "bytes", "ctime_age_seconds", "reason", "removal_id"}
        if not isinstance(row, dict) or not required <= row.keys():
            raise ValueError("scratch removal intent is unreadable")
        if row["removal_id"] != receipt.stem:
            raise ValueError("scratch removal intent identity differs from its file")
        if Path(row["path"]).parent != worker_scratch_root().absolute():
            raise ValueError("scratch removal intent belongs to another root")
        return row

    try:
        pending.mkdir(parents=True, exist_ok=True)
        _fsync_directory(pending.parent)
        _fsync_directory(directory)
        with path.open("a+b", buffering=0) as stream:
            for number, receipt in enumerate(pending.glob("*.json")):
                if number >= 32:
                    break
                row = read_intent(receipt)
                target = Path(row["path"])
                exists = target.exists() or target.is_symlink()
                row.update(
                    state="interrupted" if exists else "complete",
                    removed=not exists,
                    reconciled=True,
                    outcome="path still present; retained"
                    if exists
                    else "path absent after interrupted removal",
                )
                record(row)
                reconciled.append(row)
            report = garbage_collect_orphan_scratch(
                apply=True,
                grace_seconds=grace,
                inspect_activity=True,
                record_removal=record,
                cursor_path=directory / f"scratch-sweep-{_short_hostname()}.json",
            )
            report["reconciled_removals"] = reconciled
            return report
    except (OSError, ValueError, RuntimeError, CrewError) as exc:
        log(f"crew scratch sweep unavailable: {exc}", file=sys.stderr)
        return {"error": str(exc), "reconciled_removals": reconciled}


def sample_node_disk(environ: Mapping[str, str] | None = None) -> int:
    """Publish one local disk reading and emit the health series' four fields.

    The reading is published before anything else this pass does. The scratch
    sweep runs in its own step afterwards (``reclaim_node_scratch``), because it
    costs tens of seconds under load: inside this step it ran ahead of the
    reading, outran the sampler's own bound, and left a pass that published
    nothing at all.
    """
    environ = os.environ if environ is None else environ
    mount = Path(environ.get(NODE_DISK_ROOT_ENV) or "/tmp")  # noqa: S108 - node-local
    try:
        sample = node_disk_snapshot(mount, reserve_bytes=node_disk_reserve_bytes())
        sample["job_id"] = environ.get("SLURM_JOB_ID", "")
        write_json_atomically(state_directory(environ) / NODE_DISK_RECORD, sample)
    except OSError as exc:
        log(f"local disk reading unavailable for {mount}: {exc}", file=sys.stderr)
        return 1
    print(
        *(
            sample[key]
            for key in ("total_bytes", "used_bytes", "free_bytes", "free_inodes")
        )
    )
    return 0


def reclaim_node_scratch(environ: Mapping[str, str] | None = None) -> int:
    """Reclaim unowned scratch and record the census on the published reading."""
    environ = os.environ if environ is None else environ
    scratch = reclaim_unowned_scratch(environ)
    path = state_directory(environ) / NODE_DISK_RECORD
    try:
        sample = json.loads(path.read_text())
    except (OSError, ValueError):
        # No reading was published to annotate; the sweep's own outcome is
        # reported by the row it wrote, and the pass keeps its next step.
        return 0
    if not isinstance(sample, dict):
        return 0
    sample["crew_scratch"] = scratch
    try:
        write_json_atomically(path, sample)
    except OSError as exc:
        log(f"scratch census not recorded: {exc}", file=sys.stderr)
        return 1
    return 0


def published_scratch_census(
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """The scratch sizes this host last published, or ``None`` when it published none.

    The settling pass reclaims an over-budget copy of a run whose worker has
    exited, and it runs ahead of every launch and resume. It therefore may not
    walk a live tree to size it: the walk belongs to the sampler on the host
    that holds the copies, and its result rides the published reading. A
    reading written by another host is not this host's census, and a reader
    that took it would reclaim a copy it has never seen.
    """
    directory = state_directory(environ)
    try:
        sample = json.loads((directory / NODE_DISK_RECORD).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(sample, dict) or sample.get("node") != _short_hostname():
        return None
    census = sample.get("crew_scratch")
    if not isinstance(census, dict) or not census.get("root"):
        return None
    # The census itself carries no observation time; the reading it rode in does,
    # and a receipt that names its bytes should name the moment they were taken.
    return {**census, "utc": str(sample.get("utc") or "")}


def published_node_disk_sample(
    environ: Mapping[str, str] | None = None,
    *,
    now: datetime | None = None,
    max_age_seconds: int | None = None,
) -> dict[str, Any] | None:
    """Read a current sample, refusing unavailable data for a known fleet.

    No fleet record means no known target. Once a target is known, missing,
    malformed, mismatched or expired readings cannot stand in for usable space.
    """
    directory = state_directory(environ)
    try:
        fleet = json.loads((directory / RECORD_NAME).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(fleet, dict) or not fleet.get("node"):
        return None
    path = directory / NODE_DISK_RECORD
    target = f"Fleet node {fleet['node']} disk sample {path}"
    try:
        sample = json.loads(path.read_text())
    except FileNotFoundError as exc:
        raise NodeDiskSampleError("missing", f"{target} is missing") from exc
    except (OSError, ValueError) as exc:
        raise NodeDiskSampleError(
            "unreadable", f"{target} is unreadable: {exc}"
        ) from exc
    return validated_published_disk_sample(
        sample,
        target=target,
        node=str(fleet.get("node") or ""),
        job_id=str(fleet.get("job_id") or ""),
        now=now,
        max_age_seconds=max_age_seconds,
    )


def validated_published_disk_sample(
    sample: Any,
    *,
    target: str,
    node: str,
    job_id: str,
    now: datetime | None = None,
    max_age_seconds: int | None = None,
) -> dict[str, Any]:
    """Refuse a published reading that cannot stand in for usable space.

    The one reader of a published node-disk record, shared by the fleet node's
    sample and the reservation node's, so a reading accepted for one is judged
    by the same rules for the other: it must be an object, name the job and node
    it was read for, carry a readable timestamp inside the freshness limit, and
    hold figures that agree with their own reserve verdict.
    """
    from reckon._timestamps import parse_utc

    if not isinstance(sample, dict):
        raise NodeDiskSampleError("unreadable", f"{target} is not an object")
    if (
        str(sample.get("job_id") or "") != str(job_id)
        or str(sample.get("node") or "").split(".")[0] != str(node or "").split(".")[0]
    ):
        raise NodeDiskSampleError(
            "unreadable", f"{target} belongs to another job or node"
        )
    sampled_at = parse_utc(sample.get("utc"))
    if sampled_at is None:
        raise NodeDiskSampleError("unreadable", f"{target} has no readable timestamp")
    moment = now if now is not None else datetime.now(UTC)
    age = (moment - sampled_at).total_seconds()
    limit = (
        max_age_seconds
        if max_age_seconds is not None
        else node_disk_sample_max_age_seconds()
    )
    if age < 0:
        raise NodeDiskSampleError("unreadable", f"{target} is dated in the future")
    if age > limit:
        recorded = sample.get("sampler_pid")
        sampler_pid = (
            recorded
            if isinstance(recorded, int) and not isinstance(recorded, bool)
            else None
        )
        named = (
            "sampler process unrecorded"
            if sampler_pid is None
            else f"published by sampler pid {sampler_pid}"
        )
        raise NodeDiskSampleError(
            "stale",
            f"{target} is {age:.1f} seconds old, beyond its {limit}-second "
            f"freshness limit ({named})",
            age_seconds=age,
            sampler_pid=sampler_pid,
        )
    for key in (
        "total_bytes",
        "used_bytes",
        "free_bytes",
        "free_inodes",
        "reserve_bytes",
    ):
        value = sample.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise NodeDiskSampleError("unreadable", f"{target} has no readable {key}")
    if not isinstance(sample.get("mount"), str) or not sample["mount"]:
        raise NodeDiskSampleError("unreadable", f"{target} has no readable mount")
    if not isinstance(sample.get("under_reserve"), bool) or sample["under_reserve"] != (
        sample["free_bytes"] < sample["reserve_bytes"]
    ):
        raise NodeDiskSampleError(
            "unreadable", f"{target} has inconsistent reserve data"
        )
    entries = sample.get("largest_entries")
    if not isinstance(entries, list) or any(
        not isinstance(entry, dict) or not {"path", "owner", "bytes"} <= entry.keys()
        for entry in entries
    ):
        raise NodeDiskSampleError(
            "unreadable", f"{target} has unreadable owner entries"
        )
    return sample


def node_disk_obligation(project: str) -> dict[str, Any] | None:
    """Read the owning fleet's published sample, never the reader's own disk."""
    environ = dict(os.environ)
    environ[FLEET_NAME_ENV] = fleet_for_project(project)
    try:
        sample = published_node_disk_sample(environ)
    except NodeDiskSampleError as exc:
        return node_disk_reading_obligation(exc)
    return node_disk_pressure(sample) if sample is not None else None


TEST_PROCESS_SAMPLE = "test-processes.json"
LIGHT_TEST_SECONDS = 60
LIGHT_TEST_FILES = 2
LIGHT_TEST_WORKERS = 4


def test_runner_arguments(argv: Sequence[str]) -> list[str] | None:
    """Recognise an executed test runner, never a word in a service's arguments."""
    if not argv:
        return None
    program = Path(argv[0]).name
    if program in {"pytest", "py.test", "ctest"}:
        return list(argv[1:])
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", program):
        rest = list(argv[1:])
        while rest and rest[0] in {"-u", "-B", "-I", "-E", "-s", "-S"}:
            rest.pop(0)
        if rest[:2] in (["-m", "pytest"], ["-m", "unittest"]):
            return rest[2:]
        if rest and Path(rest[0]).name in {"pytest", "py.test"}:
            return rest[1:]
    return None


def light_test_command(argv: Sequence[str]) -> bool:
    """Prove a pytest invocation names at most two files and four workers.

    Unknown options are counted conservatively: they cannot prove the light
    exception. Only pytest file selectors qualify; ctest and discovery do not.
    """
    args = test_runner_arguments(argv)
    if args is None or Path(argv[len(argv) - len(args) - 1]).name not in {
        "pytest",
        "py.test",
    }:
        return False
    files: set[str] = set()
    workers = 0
    valued = {"-k", "-m", "-p", "--tb", "--maxfail", "--basetemp", "--timeout"}
    flags = {
        "-q",
        "-v",
        "-vv",
        "-x",
        "-s",
        "--disable-warnings",
        "--no-header",
        "--no-summary",
    }
    while args:
        arg = args.pop(0)
        option, separator, value = arg.partition("=")
        if option in {"-n", "--numprocesses"} or (arg.startswith("-n") and arg != "-n"):
            value = (
                value
                if separator
                else (
                    arg[2:]
                    if arg.startswith("-n") and len(arg) > 2
                    else (args.pop(0) if args else "")
                )
            )
            if not value.isdecimal():
                return False
            workers = int(value)
        elif option in valued:
            if not separator and not args:
                return False
            if not separator:
                args.pop(0)
        elif arg in flags:
            continue
        elif arg.startswith("-"):
            return False
        else:
            path = arg.split("::", 1)[0]
            if not path.endswith(".py"):
                return False
            files.add(path)
    return 0 < len(files) <= LIGHT_TEST_FILES and workers <= LIGHT_TEST_WORKERS


def fleet_test_processes(
    processes: Sequence[Mapping[str, Any]], *, observed_at: str, job_id: str
) -> dict[str, Any]:
    """Count disjoint runner trees and their RSS, including helper descendants."""
    table = {int(row["pid"]): row for row in processes}
    runners = {
        pid
        for pid, row in table.items()
        if test_runner_arguments(row["argv"]) is not None
    }

    def ancestry(pid: int) -> Iterator[int]:
        seen: set[int] = set()
        while pid in table and pid not in seen:
            seen.add(pid)
            yield pid
            pid = int(table[pid]["ppid"])

    roots = {
        pid for pid in runners if not (set(ancestry(int(table[pid]["ppid"]))) & runners)
    }
    members: dict[int, list[Mapping[str, Any]]] = {pid: [] for pid in roots}
    for pid, row in table.items():
        root = next((parent for parent in ancestry(pid) if parent in roots), None)
        if root is not None:
            members[root].append(row)
    trees = []
    for pid in sorted(roots):
        row = table[pid]
        descendants = members[pid]
        cpu = sum(float(child["cpu_seconds"]) for child in descendants)
        if (
            light_test_command(row["argv"])
            and float(row["elapsed_seconds"]) <= LIGHT_TEST_SECONDS
            and cpu <= LIGHT_TEST_SECONDS
        ):
            continue
        run_id = next(
            (
                str(table[parent].get("run_id") or "")
                for parent in ancestry(pid)
                if table[parent].get("run_id")
            ),
            "",
        )
        trees.append(
            {
                "pid": pid,
                "run_id": run_id,
                "command": shlex.join(row["argv"]),
                "process_count": len(descendants),
                "rss_bytes": sum(int(child["rss_bytes"]) for child in descendants),
            }
        )
    return {
        "observed_at": observed_at,
        "job_id": job_id,
        "trees": trees,
        "tree_count": len(trees),
        "process_count": sum(tree["process_count"] for tree in trees),
        "rss_bytes": sum(tree["rss_bytes"] for tree in trees),
    }


def read_fleet_processes(proc: Path, job_id: str) -> list[dict[str, Any]]:
    """Read this user's processes in the allocation, independently of inherited env."""
    uptime = float((proc / "uptime").read_text().split()[0])
    ticks = os.sysconf("SC_CLK_TCK")
    job = re.compile(r"(?:^|/)job_" + re.escape(job_id) + r"(?:/|$)")
    rows = []
    for directory in proc.iterdir():
        if not directory.name.isdecimal():
            continue
        try:
            if directory.stat().st_uid != os.getuid():
                continue
            if not job.search((directory / "cgroup").read_text()):
                continue
            fields = (directory / "stat").read_text().rsplit(")", 1)[1].split()
            status = (directory / "status").read_text()
            rss = re.search(r"^VmRSS:\s+(\d+)\s+kB", status, re.MULTILINE)
            argv = (
                (directory / "cmdline")
                .read_bytes()
                .decode("utf-8", "replace")
                .rstrip("\0")
                .split("\0")
            )
            environment = (directory / "environ").read_bytes().split(b"\0")
            run_id = next(
                (
                    value.partition(b"=")[2].decode("utf-8", "replace")
                    for value in environment
                    if value.startswith(b"RECKON_RUN_ID=")
                ),
                "",
            )
            rows.append(
                {
                    "pid": int(directory.name),
                    "ppid": int(fields[1]),
                    "argv": argv,
                    "run_id": run_id,
                    "rss_bytes": int(rss[1]) * 1024 if rss else 0,
                    "elapsed_seconds": max(0, uptime - int(fields[19]) / ticks),
                    # Reaped children no longer appear as descendants in this table.
                    "cpu_seconds": sum(int(fields[index]) for index in (11, 12, 13, 14))
                    / ticks,
                }
            )
        except (FileNotFoundError, ProcessLookupError):
            continue
    return rows


def sample_fleet_tests(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Persist one attributed sample; a failed process read never publishes zero."""
    from reckon.crew.run_paths import crew_home

    environ = os.environ if environ is None else environ
    job_id = environ["SLURM_JOB_ID"]
    sample = fleet_test_processes(
        read_fleet_processes(Path(environ.get("FLEET_PROC_DIR", "/proc")), job_id),
        observed_at=_utc_now(),
        job_id=job_id,
    )
    for tree in sample["trees"]:
        run_id = tree["run_id"]
        pointer = {}
        if re.fullmatch(r"[A-Za-z0-9._-]+", run_id):
            with suppress(OSError, ValueError):
                pointer = json.loads(
                    (crew_home() / "live" / f"{run_id}.json").read_text()
                )
        tree["project"] = str(pointer.get("project") or "")
        tree["session"] = str(pointer.get("session") or "")
    directory = state_directory(environ)
    directory.mkdir(parents=True, exist_ok=True)
    _write_json(directory / TEST_PROCESS_SAMPLE, sample)
    return sample


def fleet_test_obligations(
    project: str, session: str, *, now: datetime
) -> list[dict[str, Any]]:
    """Route a fresh fleet sample to the coordinator that owns each offending run."""
    from reckon._timestamps import parse_utc

    directory = state_directory()
    try:
        sample = json.loads((directory / TEST_PROCESS_SAMPLE).read_text())
        record = json.loads((directory / RECORD_NAME).read_text())
        observed = parse_utc(sample["observed_at"])
        if (
            observed is None
            or sample["job_id"] != str(record["job_id"])
            or not 0 <= (now - observed).total_seconds() <= 180
        ):
            return []
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return [
        {
            "kind": "fleet-test-processes",
            "run_id": tree["run_id"],
            "age_seconds": int((now - observed).total_seconds()),
            "reason": f"Fleet job {sample['job_id']} runs a test tree ({tree['rss_bytes']} resident bytes): {tree['command']}",
            "next_command": f"Move the test command to all_debug for run {tree['run_id']}: {tree['command']}",
        }
        for tree in sample["trees"]
        if tree.get("project") == project and tree.get("session") == session
    ]


#: A duty naming a producer start that failed while the session holds work in
#: the project. It is owed per session, not per run: one failing producer leaves
#: every session whose work it would have swept with the same absence, and each
#: of them reads it on the surface it already reads its duties from.
PRODUCER_START_FAILED_DUTY_KIND = "producer-start-failed"


def producer_start_failure_obligations(
    project: str,
    session: str,
    *,
    now: datetime,
    pointers: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """The duty a failed producer start owes a session holding work in its project.

    The failure is read through the watcher's own state, so a producer that is
    live, or one that took the seat after the failure, raises nothing: the
    record is then history and the project is staffed. The row quotes the
    producer's own last line, because the reason a producer could not start is
    the only thing that says what to fix, and names the log the whole traceback
    went to.
    """
    from reckon.crew import watch_unit

    failure = watch_unit.producer_start_failure(project)
    if failure is None:
        return []
    if str(failure.get("project") or project) != project:
        return []
    if not any(str(pointer.get("session") or "") == session for pointer in pointers):
        return []
    message = str(failure.get("message") or "").strip()
    status = failure.get("exit_status")
    log = str(failure.get("log_path") or watch_unit.watch_log_path(project))
    return [
        {
            "kind": PRODUCER_START_FAILED_DUTY_KIND,
            "run_id": "",
            "age_seconds": max(0, int(now.timestamp() - float(failure["failed_at"]))),
            "reason": (
                f"the watch producer for {project} could not start "
                f"(exit status {status}): {message or 'it exited without a message'}"
            ),
            "next_command": (
                f"make the producer start and re-arm it with "
                f"`reckon crew watch --ensure --project {project}`; its log is "
                f"{log}"
            ),
        }
    ]


def stripped_variables(environ: Mapping[str, str]) -> list[str]:
    """Name the inherited variables the fleet must not pass on."""
    return [
        name
        for name in environ
        if name.startswith(STRIPPED_PREFIXES) or name in STRIPPED_NAMES
    ]


def strip_inherited_variables(environ: MutableMapping[str, str]) -> list[str]:
    """Drop the inherited session variables in place, and name what was dropped."""
    removed = stripped_variables(environ)
    for name in removed:
        environ.pop(name, None)
    return removed


def runtime_directory(environ: Mapping[str, str] | None = None) -> Path:
    """The private node-local runtime directory this batch step owns."""
    environ = os.environ if environ is None else environ
    override = environ.get(RUNTIME_DIR_ENV)
    if override:
        return Path(override)
    return Path("/tmp") / f"{os.getuid()}{DEFAULT_RUNTIME_SUFFIX}"  # noqa: S108 - node-local


def fleet_name(environ: Mapping[str, str] | None = None) -> str:
    """The fleet this process belongs to: the named one, else the catch-all."""
    environ = os.environ if environ is None else environ
    return (environ.get(FLEET_NAME_ENV) or "").strip() or CATCH_ALL_FLEET


def fleet_state_directory(name: str | None) -> Path:
    """Where the named fleet publishes its record; the root for the catch-all.

    A fleet name reaches a path, so it is restricted to a plain name.
    """
    root = Path.home().joinpath(*DEFAULT_STATE_PARTS)
    if not name or name == CATCH_ALL_FLEET:
        return root
    if not SAFE_NAME.fullmatch(name):
        raise ValueError(f"unsafe fleet name: {name!r}")
    return root / FLEETS_DIRECTORY_NAME / name


def state_directory(environ: Mapping[str, str] | None = None) -> Path:
    """Where the fleet publishes the record naming where it lives.

    An explicit state directory wins; otherwise the fleet's name chooses it, so
    every process a named fleet starts reads and writes that fleet's own state.
    """
    environ = os.environ if environ is None else environ
    override = environ.get(STATE_DIR_ENV)
    if override:
        return Path(override)
    return fleet_state_directory(environ.get(FLEET_NAME_ENV))


def fleets_config_path(environ: Mapping[str, str] | None = None) -> Path:
    """The file naming each fleet with a node of its own and the projects on it."""
    return config_directory(environ) / FLEETS_FILE_NAME


def declared_fleets(environ: Mapping[str, str] | None = None) -> dict[str, list[str]]:
    """Each named fleet and the projects whose sessions and workers it hosts.

    The file maps a fleet name to a list of project names. A project named by
    no fleet belongs to the catch-all. An absent or unreadable file declares no
    named fleet, and an entry that is not a safe name with a list of project
    names is refused on its own.
    """
    path = fleets_config_path(environ)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log(f"fleets config {path} unreadable: {type(exc).__name__}: {exc}")
        return {}
    if not isinstance(raw, Mapping):
        log(f"fleets config {path} is {type(raw).__name__}, not a mapping")
        return {}
    fleets: dict[str, list[str]] = {}
    for name, projects in raw.items():
        if (
            not isinstance(name, str)
            or not SAFE_NAME.fullmatch(name)
            or name == CATCH_ALL_FLEET
            or not isinstance(projects, list)
            or not all(isinstance(project, str) and project for project in projects)
        ):
            log(f"refused fleet {name!r}: expected a plain name and a project list")
            continue
        fleets[name] = list(projects)
    return fleets


def fleet_for_project(project: str, environ: Mapping[str, str] | None = None) -> str:
    """The fleet whose node hosts a project's workers."""
    for name, projects in declared_fleets(environ).items():
        if project in projects:
            return name
    return CATCH_ALL_FLEET


def session_tmp_root(environ: Mapping[str, str] | None = None) -> Path:
    """The node-local root holding each allocation's session temp directory."""
    environ = os.environ if environ is None else environ
    return Path(environ.get(SESSION_TMP_ROOT_ENV) or SESSION_TMP_ROOT)


def session_tmp_directory(
    environ: Mapping[str, str] | None = None, session: str | None = None
) -> Path:
    """The allocation's disk directory, optionally narrowed to one session."""
    environ = os.environ if environ is None else environ
    job = (environ.get("SLURM_JOB_ID") or "").strip() or "nojob"
    if not SAFE_NAME.fullmatch(job):
        raise ValueError("unsafe allocation name")
    directory = session_tmp_root(environ) / f"{os.getuid()}{SESSION_TMP_INFIX}{job}"
    if session is not None:
        if not SAFE_NAME.fullmatch(session):
            raise ValueError("unsafe session name")
        directory /= session
    return directory


def _scratch_disk(directory: Path) -> Path:
    """Reject memory-backed mounts, including paths reached through symlinks."""
    from reckon.crew.dispatch_admission import path_filesystem_type

    resolved = directory.resolve()
    mount_type = path_filesystem_type(resolved)
    if mount_type not in {"ext4", "xfs", "btrfs", "zfs", "overlay"}:
        raise ValueError(
            f"session scratch requires local disk: {resolved} ({mount_type})"
        )
    return resolved


def prepare_session_tmp(
    environ: Mapping[str, str] | None = None, session: str | None = None
) -> Path:
    """Create private scratch on local disk; never fall back to untracked scratch."""
    directory = session_tmp_directory(environ, session)
    _scratch_disk(directory)
    if directory.is_symlink():
        raise ValueError(f"session scratch directory is a symlink: {directory}")
    directory.mkdir(parents=True, exist_ok=True)
    if directory.stat().st_uid != os.getuid():
        raise ValueError(f"session scratch directory has another owner: {directory}")
    os.chmod(directory, 0o700)
    return directory


def session_scratch_limits() -> tuple[int, float]:
    """The per-session bytes and aggregate disk share from host flight layers."""
    from reckon import flight

    config = flight.resolve().config["session_scratch"]
    return int(config["max_bytes"]), float(config["disk_share"])


def session_scratch_sample(
    environ: Mapping[str, str] | None = None,
    *,
    limits: tuple[int, float] | None = None,
) -> dict[str, Any]:
    """Sample allocated file bytes without following links or treating errors as zero.

    The largest immediate directory names a subtree the session can act on.
    Files directly in the session directory are attributed to that directory.
    A bounded walk refuses an incomplete reading rather than publishing a zero.
    """
    directory = prepare_session_tmp(environ)
    max_bytes, share = session_scratch_limits() if limits is None else limits
    disk = shutil.disk_usage(directory)
    deadline = time.monotonic() + 15
    sessions = []
    for child in sorted(directory.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        groups: dict[str, int] = {}
        for root, dirs, files in os.walk(
            child, followlinks=False, onerror=_scratch_walk_error
        ):
            if time.monotonic() > deadline:
                raise TimeoutError("session scratch sample exceeded 15 seconds")
            dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
            relative = Path(root).relative_to(child)
            group = child if not relative.parts else child / relative.parts[0]
            for name in files:
                if time.monotonic() > deadline:
                    raise TimeoutError("session scratch sample exceeded 15 seconds")
                path = Path(root) / name
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    groups[str(group)] = (
                        groups.get(str(group), 0) + info.st_blocks * 512
                    )
        used = sum(groups.values())
        largest = max(groups, key=groups.get) if groups else None
        sessions.append(
            {
                "session": child.name,
                "path": str(child),
                "bytes": used,
                "largest_directory": largest,
                "largest_bytes": groups.get(largest, 0),
            }
        )
    total = sum(row["bytes"] for row in sessions)
    cap = int(disk.total * share)
    obligations = [
        {
            "kind": "session-scratch-over-bound",
            **row,
            "bound_bytes": max_bytes,
            "total_bytes": total,
            "disk_share_bytes": cap,
            "reason": f"session {row['session']} scratch {row['bytes']} bytes; "
            f"bound {max_bytes}; total {total}/{cap}; "
            f"reduce largest directory {row['largest_directory']}",
        }
        for row in sessions
        if row["bytes"] > max_bytes or (total >= cap and row["bytes"])
    ]
    return {
        "utc": _utc_now(),
        "job_id": (environ or os.environ).get("SLURM_JOB_ID", ""),
        "sessions": sessions,
        "total_bytes": total,
        "bound_bytes": max_bytes,
        "disk_share_bytes": cap,
        "obligations": obligations,
    }


def _scratch_walk_error(error: OSError) -> None:
    raise error


def session_scratch_snapshot_path(environ: Mapping[str, str] | None = None) -> Path:
    """The fleet's atomic scratch reading shared with obligation readers."""
    from reckon.crew.run_paths import crew_home

    name = fleet_name(environ)
    if not SAFE_NAME.fullmatch(name):
        raise ValueError("unsafe fleet name")
    return crew_home() / "fleet-health" / f"{name}-session-scratch.json"


def sample_session_scratch(environ: Mapping[str, str] | None = None) -> int:
    """Persist the session readings and surface current duties in the fleet notice."""
    environ = os.environ if environ is None else environ
    try:
        sample = session_scratch_sample(environ)
    except (OSError, ValueError, TimeoutError) as exc:
        with redirect_stdout(sys.stderr):
            alert(f"session scratch sample unknown: {exc}", environ)
        print("unknown")
        return 1
    state = state_directory(environ)
    health = state / "health"
    health.mkdir(parents=True, exist_ok=True)
    path = health / f"{sample['job_id']}-{_short_hostname()}-session-scratch.jsonl"
    with path.open("a", encoding="utf-8") as output:
        output.write(json.dumps(sample) + "\n")
    bindings: dict[str, str] = {}
    try:
        rows = (state / "sessions.tsv").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        rows = []
    for row in rows:
        fields = row.split("\t")
        if len(fields) == 5:
            bindings[fields[4]] = fields[1]
    sample["session_bindings"] = bindings
    snapshot = session_scratch_snapshot_path(environ)
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    _write_json(snapshot, sample)
    with redirect_stdout(sys.stderr):
        for item in sample["obligations"]:
            alert(f"{sample['utc']} obligation: {item['reason']}", environ)
    if sample["obligations"]:
        (state / NOTICE_NAME).write_text(
            "\n".join(item["reason"] for item in sample["obligations"]) + "\n"
        )
    print(sample["total_bytes"])
    return 0


def remove_stale_session_tmp(environ: Mapping[str, str] | None = None) -> list[Path]:
    """Remove session temp directories other allocations left on this node.

    The fleet holds its node exclusively, so a directory of this user's naming
    another job belongs to a fleet that has ended. Each removal is logged.
    """
    own = session_tmp_directory(environ)
    removed: list[Path] = []
    prefix = f"{os.getuid()}{SESSION_TMP_INFIX}"
    try:
        candidates = list(session_tmp_root(environ).iterdir())
    except OSError:
        return removed
    for candidate in candidates:
        if candidate == own or not candidate.name.startswith(prefix):
            continue
        with suppress(OSError):
            if candidate.is_dir() and candidate.stat().st_uid == os.getuid():
                shutil.rmtree(candidate)
                removed.append(candidate)
                log(f"removed stale session temp {candidate}")
    return removed


def reserve_fleet_projects(environ: Mapping[str, str] | None = None) -> list[str]:
    """Point each project of this named fleet at this allocation for its workers.

    A named fleet hosts its projects' workers on its own node, so on start it
    publishes a reservation keyed by each of its projects naming its job. The
    catch-all publishes nothing here: its reservation is the shared one, held
    and moved by the reservation commands as before. A failure is logged and
    the fleet carries on, since its sessions do not depend on it.
    """
    environ = os.environ if environ is None else environ
    name = fleet_name(environ)
    job = (environ.get("SLURM_JOB_ID") or "").strip()
    if name == CATCH_ALL_FLEET or not job:
        return []
    from reckon.crew import placement

    reserved: list[str] = []
    for project in declared_fleets(environ).get(name, []):
        try:
            placement.replace_reservation(job_id=job, project=project, keyed=True)
        except Exception as exc:  # noqa: BLE001 - logged; the fleet carries on
            log(f"could not reserve job {job} for {project}: {exc}")
            continue
        reserved.append(project)
        log(f"reserved job {job} for {project}'s workers")
    return reserved


def prepare_runtime(environ: MutableMapping[str, str] | None = None) -> Path:
    """Create the private runtime directory and point the fleet at it.

    The directory is mode 0700 because it holds both zellij's sockets and the
    agent harness's cross-session sockets, which are reachable by anyone who can
    walk to them.
    """
    environ = os.environ if environ is None else environ
    runtime = runtime_directory(environ)
    runtime.mkdir(parents=True, exist_ok=True)
    os.chmod(runtime, 0o700)
    socket_dir = runtime / "zellij"
    socket_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(socket_dir, 0o700)
    environ["XDG_RUNTIME_DIR"] = str(runtime)
    environ["ZELLIJ_SOCKET_DIR"] = str(socket_dir)
    # Node-local scratch is pinned rather than taken from TMPDIR: the allocator
    # may point TMPDIR at shared storage, and the fleet's runtime sockets must
    # live on the node that holds them. Session starts narrow scratch to their
    # own child directory; the supervisor uses the allocation directory.
    environ["TMPDIR"] = str(prepare_session_tmp(environ))
    environ["FLEET_JOB_ID"] = environ.get("SLURM_JOB_ID", "")
    return runtime


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Write JSON atomically, so a reader never sees a half-written record.

    The parent directory is never created: a run directory a discard has removed
    must stay removed, so a write into one that is gone is a deliberate refusal
    rather than a resurrection. That is why the shared writer is asked not to
    create the parent.
    """
    write_json_atomically(
        path,
        payload,
        indent=2,
        sort_keys=True,
        fsync=False,
        mode=0o600,
        create_parents=False,
    )


def publish_record(runtime: Path, environ: Mapping[str, str] | None = None) -> Path:
    """Publish where the fleet lives, so the connection side can resolve it."""
    environ = os.environ if environ is None else environ
    state = state_directory(environ)
    state.mkdir(parents=True, exist_ok=True)
    record = {
        "job_id": environ.get("SLURM_JOB_ID", ""),
        "node": _short_hostname(),
        "runtime_dir": str(runtime),
        "started_at": _utc_now(),
    }
    path = state / RECORD_NAME
    _write_json(path, record)
    return path


def _scheduler_job_state(job_id: str) -> str | None:
    """The scheduler's state word for ``job_id``, or None when it cannot say."""
    try:
        result = subprocess.run(
            ["squeue", "-h", "-j", job_id, "-o", "%T"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode:
        return None
    words = result.stdout.split()
    return words[0] if words else None


def superseding_job(
    environ: Mapping[str, str] | None = None,
    *,
    job_state: Callable[[str], str | None] = _scheduler_job_state,
) -> str | None:
    """The running allocation the published record names, when it is not ours.

    A migration promotes a new allocation by publishing its record. The old
    supervisor keeps running until its allocation is retired, and every
    start or re-execution of it would otherwise publish its own record over
    the new one, sending every connection back to the node the fleet left.
    A record naming a job the scheduler no longer runs is a fleet that died,
    and a fresh start takes it over as before.
    """
    environ = os.environ if environ is None else environ
    own = (environ.get("SLURM_JOB_ID") or "").strip()
    if not own:
        return None
    try:
        record = json.loads(
            (state_directory(environ) / RECORD_NAME).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    if not isinstance(record, Mapping):
        return None
    other = str(record.get("job_id") or "").strip()
    if not other or other == own:
        return None
    if job_state(other) in {"RUNNING", "CONFIGURING"}:
        return other
    return None


def record_of_own_job(environ: Mapping[str, str] | None = None) -> Mapping | None:
    """The published fleet record when it names this allocation's job, else None.

    The record is where a fleet says which allocation is hosting it, so every
    reader that asks whether this start continues that fleet reads it here: a
    restart carries the dead node's record forward, a migration still in
    progress leaves another job's record in place.
    """
    environ = os.environ if environ is None else environ
    job = (environ.get("SLURM_JOB_ID") or "").strip()
    if not job:
        return None
    try:
        previous = json.loads(
            (state_directory(environ) / RECORD_NAME).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    if not isinstance(previous, Mapping):
        return None
    if str(previous.get("job_id") or "") != job:
        return None
    return previous


def requeue_notice(environ: Mapping[str, str] | None = None) -> str | None:
    """The notice for an allocation restarted on another node, or None.

    A requeued allocation keeps its job id and starts again elsewhere, so a
    record naming this job on a different node means every session on that node
    died. Nothing else says so: the requeue truncates the batch log, and the
    lost node refuses SSH once no job of this user runs there. Read before this
    start publishes its own record over the old one.
    """
    environ = os.environ if environ is None else environ
    previous = record_of_own_job(environ)
    if previous is None:
        return None
    job = (environ.get("SLURM_JOB_ID") or "").strip()
    lost = str(previous.get("node") or "")
    node = _short_hostname()
    if not lost or lost == node:
        return None
    state = state_directory(environ)
    return (
        f"{_utc_now()} fleet job {job} restarted on {node} after losing {lost}. "
        f"Every session on {lost} died; each pane started through fleet-claude "
        "reruns its own conversation, and sessions.tsv in the fleet state "
        "directory maps pane to conversation for any that do not. Last node "
        f"samples: {state / 'health' / f'{job}-{lost}.tsv'}. Check the cause "
        f"with: sacct -j {job} -D -o JobID,State,Start,End,NodeList"
    )


def restarted_own_job(environ: Mapping[str, str] | None = None) -> bool:
    """Whether this standby start is a restart of the fleet the record names.

    A requeued allocation keeps its job id and starts its batch script again on
    another node, which starts the supervisor in standby a second time. When the
    published record already names this job and SLURM reports a restart, there
    is no migration left to hold for: this start continues the fleet the dead
    node hosted, so it promotes itself rather than standing by indefinitely. A
    standby whose record names another job is a migration still in progress and
    keeps standing by.
    """
    environ = os.environ if environ is None else environ
    try:
        restarts = int((environ.get("SLURM_RESTART_COUNT") or "0").strip() or 0)
    except ValueError:
        return False
    return restarts > 0 and record_of_own_job(environ) is not None


def announce_requeue(environ: Mapping[str, str] | None = None) -> str | None:
    """Record a requeue where the next attach shows it, and return the notice."""
    environ = os.environ if environ is None else environ
    notice = requeue_notice(environ)
    if notice is None:
        return None
    alert(notice, environ)
    state = state_directory(environ)
    (state / NOTICE_NAME).write_text(notice + "\n", encoding="utf-8")
    return notice


def apply_task_ceiling(environ: Mapping[str, str] | None = None) -> int:
    """Lower this process's soft task limit to the fleet ceiling, and return it.

    Every descendant inherits the soft limit. An existing limit tighter than the
    ceiling is kept, and the hard limit is never touched.
    """
    environ = os.environ if environ is None else environ
    try:
        ceiling = int(str(environ.get(NPROC_ENV) or DEFAULT_NPROC))
    except ValueError:
        ceiling = DEFAULT_NPROC
    soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)
    if hard != resource.RLIM_INFINITY:
        ceiling = min(ceiling, hard)
    if soft != resource.RLIM_INFINITY and soft <= ceiling:
        return soft
    resource.setrlimit(resource.RLIMIT_NPROC, (ceiling, hard))
    return ceiling


def start_health_sampler(environ: Mapping[str, str] | None = None) -> int | None:
    """Replace the runtime's sampler with a child running the current script."""
    environ = os.environ if environ is None else environ
    name = environ.get(HEALTH_SAMPLER_ENV, DEFAULT_HEALTH_SAMPLER)
    if not name:
        return None
    checkout_script = _checkout_root() / "bin" / DEFAULT_HEALTH_SAMPLER
    sampler = (
        str(checkout_script)
        if name == DEFAULT_HEALTH_SAMPLER and checkout_script.is_file()
        else shutil.which(name, path=environ.get("PATH"))
    )
    if sampler is None:
        log(f"no node sampler: {name} is not on PATH")
        return None
    runtime = Path(environ.get("XDG_RUNTIME_DIR") or runtime_directory(environ))
    runtime.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(runtime / "fleet-health.handover.lock"):
        if not _stop_health_sampler(runtime):
            return None
        sampler_environment = {
            **environ,
            "XDG_RUNTIME_DIR": str(runtime),
            "RECKON_SHIM_PYTHON": sys.executable,
        }
        process = subprocess.Popen(
            [sampler],
            env=sampler_environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=None,
            start_new_session=True,
        )
    log(f"node sampler {sampler} started as pid {process.pid}")
    return process.pid


def _health_sampler_processes(runtime: Path) -> dict[int, list[str]]:
    """Processes sharing the exclusive sampler lock through descriptor 9."""
    try:
        inode = (runtime / "fleet-health.lock").stat()
    except FileNotFoundError:
        return {}
    holders = {}
    for pid, argv in all_process_cmdlines().items():
        proc = Path(f"/proc/{pid}")
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            held = (proc / "fd/9").stat()
            if (held.st_dev, held.st_ino) != (inode.st_dev, inode.st_ino):
                continue
            info = (proc / "fdinfo/9").read_text()
        except OSError:
            continue
        for line in info.splitlines():
            if not line.startswith("lock:"):
                continue
            record = line.partition(":")[2].strip()
            if record.split()[1:4] == [
                "FLOCK",
                "ADVISORY",
                "WRITE",
            ] and lock_holders_in(record, inode.st_dev, inode.st_ino):
                holders[pid] = argv
                break
    return holders


def _stop_health_sampler(runtime: Path) -> bool:
    """Stop the lock-owning shell and its tree without assuming its launch path.

    The held descriptor identifies the sampler independently of its script's
    current location or parent. Descriptor inheritance identifies its children;
    only the root shell is an incumbent. Signals target enumerated processes,
    because a manually launched sampler can share its group with other work.
    """
    from reckon.crew.process_liveness import _process_start_time, _process_stat_fields
    from reckon.crew.process_signal import _running_descendants, _signal_one

    if not lock_held("fleet-health", runtime):
        return True
    holders = _health_sampler_processes(runtime)
    candidates = []
    for pid, argv in holders.items():
        if len(argv) < 2 or Path(argv[0]).name not in {"bash", "sh", "dash"}:
            continue
        if argv[1].startswith("-"):
            continue
        fields = _process_stat_fields(pid)
        if len(fields) > 1 and int(fields[1]) not in holders:
            candidates.append(pid)
    if len(candidates) != 1:
        log(
            f"sampler replacement refused: lock held with {len(candidates)} identified owners"
        )
        return False
    pid = candidates[0]
    targets = {}
    for target in _running_descendants(pid):
        try:
            if Path(f"/proc/{target}").stat().st_uid != os.getuid():
                continue
        except OSError:
            continue
        started = _process_start_time(target)
        if started is not None:
            targets[target] = started
    shown = {target: process_cmdline(target) for target in targets}
    log(
        f"replacing sampler pid {pid}; targets {shown}; its parent and peers are outside this tree"
    )
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for target, started in targets.items():
            if _process_start_time(target) == started:
                _signal_one(
                    target, sig, reason="fleet-health-replace", allow_group=False
                )
        deadline = time.monotonic() + SERVICE_STOP_GRACE_SECONDS
        while time.monotonic() < deadline:
            with suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
            live = any(
                _process_start_time(target) == started and process_cmdline(target)
                for target, started in targets.items()
            )
            if not lock_held("fleet-health", runtime) and not live:
                return True
            time.sleep(SERVICE_POLL_SECONDS)
    log(
        f"sampler replacement refused: pid {pid} still owns its runtime or live children"
    )
    return False


def config_directory(environ: Mapping[str, str] | None = None) -> Path:
    """The user's fleet configuration directory, ``~/.config/fleet``.

    The XDG config base is resolved once, in :mod:`reckon.service`; this
    appends the directory's own name to it. A caller that isolates
    ``XDG_CONFIG_HOME`` drives the whole configuration path without reaching
    the operator's own.
    """
    return service.xdg_config_home(environ) / CONFIG_DIRECTORY_NAME


def services_config_path(environ: Mapping[str, str] | None = None) -> Path:
    """The file declaring which services the fleet runs."""
    return config_directory(environ) / SERVICES_FILE_NAME


def service_lease_directory(environ: Mapping[str, str] | None = None) -> Path:
    """Where declared services' host leases live: one place for every fleet.

    A declared service runs once across the workstation, whichever fleet's node
    runs it, so a lease one fleet holds must be visible to every other. A named
    fleet therefore takes its leases in the catch-all's state directory rather
    than its own; the catch-all keeps its state directory, which a caller may
    point elsewhere.
    """
    environ = os.environ if environ is None else environ
    if fleet_name(environ) == CATCH_ALL_FLEET:
        return state_directory(environ)
    return fleet_state_directory(None)


def service_log_directory(environ: Mapping[str, str] | None = None) -> Path:
    """Where a declared service's log is appended.

    Under the state directory rather than the config home: the state directory
    is on the shared filesystem, so a later reader can open the last ticks after
    the node that ran the service is gone.
    """
    return state_directory(environ) / SERVICE_LOG_DIRECTORY_NAME


@dataclass
class _ServiceDeclaration:
    argv: list[str]
    memory_limit_bytes: int | None = None


def declared_services(
    environ: Mapping[str, str] | None = None,
) -> dict[str, list[str]] | None:
    """The declared service commands, preserving the argv-only interface."""
    declarations = _service_declarations(environ)
    if declarations is None:
        return None
    return {name: entry.argv for name, entry in declarations.items()}


def _service_declarations(
    environ: Mapping[str, str] | None = None,
) -> dict[str, _ServiceDeclaration] | None:
    """The services the user's config declares, or None if it cannot be read.

    A file that is absent declares nothing. A file that is present but cannot
    be parsed is refused as a whole, so a caller applies no half-read file: the
    services already running are left alone rather than stopped on a misread.
    An entry naming an unsafe name or carrying no argv is refused on its own,
    and the rest of the file still applies.
    """
    path = services_config_path(environ)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        log(f"services config {path} unreadable: {type(exc).__name__}: {exc}")
        return None
    try:
        raw = json.loads(text)
    except ValueError as exc:
        log(f"services config {path} is not JSON: {exc}")
        return None
    if not isinstance(raw, Mapping):
        log(f"services config {path} is {type(raw).__name__}, not a mapping")
        return None
    services: dict[str, _ServiceDeclaration] = {}
    own_fleet = fleet_name(environ)
    for name, entry in raw.items():
        if not isinstance(name, str) or not SAFE_NAME.fullmatch(name):
            log(f"refused service name: {name!r}")
            continue
        # An entry is its argv, run by the catch-all fleet, or a mapping naming
        # the argv and the fleet whose node runs it.
        argv = entry.get("argv") if isinstance(entry, Mapping) else entry
        owner = (
            str(entry.get("fleet") or CATCH_ALL_FLEET)
            if isinstance(entry, Mapping)
            else CATCH_ALL_FLEET
        )
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(argument, str) for argument in argv)
        ):
            log(f"refused service {name}: argv is not a non-empty string list")
            continue
        if owner != own_fleet:
            continue
        limit = entry.get("memory_limit_bytes") if isinstance(entry, Mapping) else None
        if limit is not None and (
            type(limit) is not int or limit <= 0 or limit > sys.maxsize
        ):
            log(
                f"refused service {name}: memory_limit_bytes must be a positive integer"
            )
            return None
        services[name] = _ServiceDeclaration(list(argv), limit)
    return services


def lock_held(name: str, runtime: Path) -> bool:
    """Whether a copy of the service holds its lock, i.e. is running.

    The lock is the service's own, taken by the wrapper before it becomes the
    service and dropped by the kernel when the service ends. It is therefore
    held for exactly as long as a copy runs, which is what a restart decision
    and a stop both read.
    """
    path = runtime / f"{name}{SERVICE_LOCK_SUFFIX}"
    try:
        descriptor = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return False
    finally:
        os.close(descriptor)


def service_pid_path(runtime: Path, name: str) -> Path:
    """The file recording the pid of the running copy of a service."""
    return runtime / f"{name}{SERVICE_PID_SUFFIX}"


def service_lock_path(runtime: Path, name: str) -> Path:
    """The lock file a running copy of the service holds."""
    return runtime / f"{name}{SERVICE_LOCK_SUFFIX}"


def lock_holders_in(locks_text: str, device: int, inode: int) -> list[int]:
    """The pids /proc/locks lists as holding a lock on one file.

    Each holder line reads ``<n>: FLOCK ADVISORY WRITE <pid> <maj>:<min>:<inode>
    <start> <end>`` with the device numbers in hex; a line carrying ``->`` is a
    process waiting for the lock, not holding it, and is skipped.
    """
    wanted = (os.major(device), os.minor(device), inode)
    holders = set()
    for line in locks_text.splitlines():
        fields = line.split()
        if len(fields) < 6 or "->" in fields:
            continue
        parts = fields[5].split(":")
        if len(parts) != 3 or not fields[4].isdecimal():
            continue
        try:
            where = (int(parts[0], 16), int(parts[1], 16), int(parts[2]))
        except ValueError:
            continue
        if where == wanted:
            holders.add(int(fields[4]))
    return sorted(holders)


def service_lock_holders(name: str, runtime: Path) -> list[int]:
    """The pids holding a service's lock, which are copies of that service.

    The recorded pid is not always the holder: a copy the supervisor lost
    track of keeps the lock while every copy started after it waits behind it,
    and killing the recorded copy then leaves the lock held.
    """
    try:
        status = service_lock_path(runtime, name).stat()
        text = Path("/proc/locks").read_text(encoding="utf-8")
    except OSError:
        return []
    return lock_holders_in(text, status.st_dev, status.st_ino)


def _lock_inode(runtime: Path, name: str) -> int | None:
    try:
        return service_lock_path(runtime, name).stat().st_ino
    except OSError:
        return None


def _pid_record(runtime: Path, name: str) -> list[str]:
    try:
        return service_pid_path(runtime, name).read_text(encoding="utf-8").split()
    except OSError:
        return []


def recorded_service_pid(runtime: Path, name: str) -> int | None:
    """The pid recorded for a service, or None when none could be read."""
    fields = _pid_record(runtime, name)
    try:
        return int(fields[0])
    except (IndexError, ValueError):
        return None


def recorded_service_lock_inode(runtime: Path, name: str) -> int | None:
    """The inode of the lock file the recorded copy held, or None if unrecorded.

    A lock path whose inode differs from this names a file the running copy
    never took: the original was removed and a new one made beside it. The
    field is a placeholder when the inode was not known at the start, which
    reads as unrecorded in the same way.
    """
    fields = _pid_record(runtime, name)
    try:
        return int(fields[1])
    except (IndexError, ValueError):
        return None


def recorded_service_stamp(runtime: Path, name: str) -> str | None:
    """The code stamp recorded for a service's running copy, or None.

    It is field three of the record that carries the pid, so a copy's code and
    the pid naming it are read together: a service is not described by a pid
    alone, and a pid alone also cannot be compared against a checkout. A record
    written before the stamp was kept has two fields and reads as unrecorded.
    """
    fields = _pid_record(runtime, name)
    try:
        return fields[2] or None
    except IndexError:
        return None


def write_service_pid(
    runtime: Path,
    name: str,
    pid: int,
    inode: int | None = None,
    stamp: str | None = None,
) -> None:
    """Record a copy's pid, the lock inode it holds, and the code it runs.

    The positions are fixed so an older reader keeps reading the pid and the
    inode it already knows, and an inode that was not known is written as a
    placeholder rather than dropped: dropping it would shift the stamp into the
    inode field and make every comparison read the wrong value.
    """
    record = f"{pid} {'-' if inode is None else inode}"
    if stamp:
        record += f" {stamp}"
    service_pid_path(runtime, name).write_text(record + "\n", encoding="utf-8")


def process_cmdline(pid: int) -> list[str] | None:
    """The command line of a live process, or None when it cannot be read."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    return [os.fsdecode(item) for item in raw.split(b"\0") if item]


def all_process_cmdlines() -> dict[int, list[str]]:
    """Every live process's command line, read from one walk of ``/proc``.

    One walk serves all declared services, so a supervision tick pays for one
    listing rather than one per service. This process is left out: it carries
    the module's own argv and is not a copy of anything.
    """
    cmdlines: dict[int, list[str]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return cmdlines
    me = os.getpid()
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == me:
            continue
        cmdline = process_cmdline(pid)
        if cmdline:
            cmdlines[pid] = cmdline
    return cmdlines


def process_runs_service(pid: int, name: str, argv: Sequence[str]) -> bool:
    """Whether ``pid`` is a process running this service, by its command line.

    A copy's command line is the declared argv once the wrapper has exec'd it,
    and the wrapper's own argv before that. Either one names the same service,
    and neither can be inherited by an unrelated process that later reused the
    pid the way a bare "the process exists" check would mistake for the copy.
    """
    cmdline = process_cmdline(pid)
    if cmdline is None:
        return False
    return cmdline == list(argv) or cmdline == service_wrapper_argv(name, argv)


def alert(message: str, environ: Mapping[str, str] | None = None) -> Path:
    """Record an alert where a reader of the fleet sees it, and log it."""
    state = state_directory(environ)
    state.mkdir(parents=True, exist_ok=True)
    path = state / ALERTS_NAME
    with open(path, "a", encoding="utf-8") as alerts:
        alerts.write(message + "\n")
    log(message)
    return path


def next_backoff(delay: float, ran_seconds: float) -> tuple[float, float]:
    """The delay before a restart, and the one that follows it.

    Five seconds at first, doubling to the cap. A run of steady seconds or more
    starts the sequence over, so a service that ran steadily and then exited
    waits five seconds rather than a cap it reached long ago.
    """
    if ran_seconds >= STEADY_RUN_SECONDS:
        delay = FIRST_BACKOFF_SECONDS
    return delay, min(delay * 2, BACKOFF_CAP_SECONDS)


def shell_backoff_transition() -> tuple[str, str]:
    """Compile the service policy's reachable transitions for a shell holder.

    Short and steady lifetimes are the policy's two input classes. Resolve both
    through next_backoff at submission time; the shell only selects a table row
    and can continue using it while no Python interpreter works.
    """
    states = [FIRST_BACKOFF_SECONDS]
    rows: list[str] = []
    for state in states:
        if len(states) > 64:
            raise ValueError("backoff policy has no bounded transition graph")
        for name, runtime in (("short", 0.0), ("steady", STEADY_RUN_SECONDS)):
            wait, following = next_backoff(state, runtime)
            if following not in states:
                states.append(following)
            rows.append(
                f"{state:g}:{name}) delay={wait:g}; backoff_state={following:g} ;;"
            )
    transition = "\n".join(
        [
            f"if (( ran >= {STEADY_RUN_SECONDS:g} )); then run_class=steady; else run_class=short; fi",
            'case "$backoff_state:$run_class" in',
            *rows,
            "esac",
        ]
    )
    return f"backoff_state={FIRST_BACKOFF_SECONDS:g}", transition


def trim_file_ends(
    path: Path, *, limit: int, head: int, tail: int = 0
) -> tuple[bytes, bytes] | None:
    """Return a file's leading and trailing bytes, snapped to whole lines.

    Reads the first ``head`` bytes and the last ``tail`` bytes of ``path`` and
    returns them as a pair. Neither cut splits a line: the tail keeps the newest
    bytes and drops the partial line it would start in the middle of, moving
    forward to the next newline so the first line a later reader sees is whole;
    the head backs off to the last newline before its end so the last line it
    carries is whole too, a forward-reading snap of its own. A ``head`` or
    ``tail`` of zero yields the empty byte string for that side.

    Returns ``None`` when the file is absent or already within ``limit`` — the
    caller decides whether that is a no-op or a failure. The caller also decides
    what to do with the bytes: the service log writes the tail back in place
    under its open descriptor, while the run-file bound writes both halves
    described by a marker naming the original size and digest.
    """
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return None
    if size <= limit:
        return None
    tail_size = int(tail)
    head_bytes = b""
    tail_bytes = b""
    with open(path, "rb", buffering=0) as handle:
        if head:
            head_bytes = handle.read(min(head, size))
        if tail_size > 0:
            handle.seek(max(size - tail_size, 0))
            tail_bytes = handle.read()
    if head_bytes:
        boundary = head_bytes.rfind(b"\n")
        head_bytes = head_bytes[: boundary + 1] if boundary != -1 else b""
    if tail_bytes:
        boundary = tail_bytes.find(b"\n")
        if boundary != -1:
            tail_bytes = tail_bytes[boundary + 1 :]
    return head_bytes, tail_bytes


def trim_service_log(path: Path, *, limit: int, keep: int) -> bool:
    """Bound a service log, keeping its newest bytes and dropping the oldest.

    The service appends to the file directly, so the file is edited in place
    rather than replaced: the same inode is kept and its newest bytes are moved
    down to the front, under an open descriptor the running service still writes
    through. The cut is moved forward to the next line boundary, so the first
    line a later reader sees is a whole one. An absent log is not a failure.
    Returns whether anything was trimmed.
    """
    ends = trim_file_ends(path, limit=limit, head=0, tail=min(keep, limit))
    if ends is None:
        return False
    _, tail = ends
    with open(path, "rb+") as handle:
        handle.seek(0)
        handle.write(tail)
        handle.truncate()
    return True


# ── Bounding a promoted run's captured files ────────────────────────────────
#
# A promoted run's directory keeps the streams a later reader opens as
# evidence: the worker's own output, and the gate log the ledger row names. A
# run that wrote a runaway log leaves a file nothing else bounds, and the run
# directory is held for retention rather than reaped, so the file grows with
# every reader that opens it. gc therefore bounds each promoted run's captured
# file to the configured size, keeping the head and the tail around a
# one-line marker naming the original size and sha256, because a gate's command
# and its verdict sit at opposite ends of a log. A recognised binary artefact
# is reported and never touched: truncating it would corrupt it rather than
# bound what a reader opens.

RUN_FILE_BINARY_SUFFIXES = (".pt", ".h5", ".npz")

# How much of a file's head is read to look for a NUL byte. A bounded prefix is
# enough: a NUL anywhere in the head marks the file as carrying binary content.
RUN_FILE_HEAD_PROBE_BYTES = 8192

# The names a run directory uses for something that is never a source tree: a
# git directory, a virtualenv, a module cache. None is the run's captured
# output, so neither the extraction report nor the run-file walk takes one.
RUN_TREE_SKIP_NAMES = frozenset({".git", ".venv", "node_modules"})


def carries_git_directory(path: Path) -> bool:
    """Whether a tree carries a git directory, so the worktree registry owns it."""
    git = path / ".git"
    return git.is_file() or git.is_dir()


def is_run_source_tree(path: Path) -> bool:
    """Whether ``path`` is a whole source tree a worker left in a run directory.

    Two shapes: a child of a ``checkouts`` directory, and a directory named for
    a base revision (``base-source``, ``base-tree`` ...) at the run-directory
    level or under ``artifacts``. gc files each such tree under its own kind, so
    both the extraction report and the run-file walk treat these as one policy
    rather than two that can drift. A git directory, a virtualenv or a module
    cache is never a source tree.
    """
    if path.name in RUN_TREE_SKIP_NAMES:
        return False
    if path.name.startswith("base-"):
        return True
    return path.parent.name == "checkouts"


def run_directory_source_trees(run_dir: Path) -> list[Path]:
    """The source trees a worker left directly in one run directory.

    The three shapes are one level deep by construction -- ``base-*`` at the
    run-directory level, the children of ``checkouts``, and ``base-*`` under
    ``artifacts`` -- so the walk never descends a whole run tree.
    """
    trees: list[Path] = []
    if not run_dir.is_dir():
        return trees
    for parent in (run_dir, run_dir / "checkouts", run_dir / "artifacts"):
        if not parent.is_dir():
            continue
        for path in sorted(parent.iterdir()):
            if path.is_dir() and is_run_source_tree(path) and path not in trees:
                trees.append(path)
    return trees


def _run_directory_captured_files(directory: Path) -> Iterator[Path]:
    """Yield the files a run directory owns, without descending a nested tree.

    A run directory holds its captured streams directly and, beside them, whole
    source trees a worker made under ``checkouts`` or a ``base-*`` name. Those
    are reported by gc under their own kind, so the policy that names them --
    :func:`is_run_source_tree` and :func:`carries_git_directory` -- prunes them
    here too: a bound over a run's own output must not scan a checkout's every
    file to find it.
    """
    for root, dirs, names in os.walk(directory):
        current = Path(root)
        dirs[:] = [
            name
            for name in dirs
            if not (
                name in RUN_TREE_SKIP_NAMES
                or name == "checkouts"
                or is_run_source_tree(current / name)
                or carries_git_directory(current / name)
            )
        ]
        for name in names:
            yield current / name


def _run_file_is_binary(path: Path, mode: int) -> bool:
    """Whether a run file carries anything other than text, whatever its name.

    The suffix list is the cheap first test. Beyond it a file is binary when it
    carries an execute bit or when its head holds a NUL byte, so an
    extensionless binary and a script are recognised rather than hashed and
    rewritten as if they were a log. An extensionless NUL-byte file and an
    executable share the trait that a text cut corrupts them.
    """
    if path.suffix.lower() in RUN_FILE_BINARY_SUFFIXES:
        return True
    if mode & 0o111:
        return True
    with open(path, "rb", buffering=0) as handle:
        return b"\x00" in handle.read(RUN_FILE_HEAD_PROBE_BYTES)


def _skipped_run_file_row(path: Path, size: int, reason: str) -> dict[str, Any]:
    """A row for a file the bound will not touch, naming why."""
    return {
        "path": str(path),
        "size": size,
        "action": "skipped",
        "bounded": False,
        "binary": False,
        "reason": reason,
    }


def _bound_run_file(
    path: Path, *, limit_bytes: int, apply: bool, mode: int
) -> dict[str, Any]:
    """Report one run file over the limit, bounding it under ``--apply``.

    A recognised binary artefact is reported and never rewritten — ``binary``
    is set and ``action`` reads ``reported`` rather than ``bound``. A text file
    keeps its first and last half of the limit around a one-line marker naming
    the original size and sha256, so the result is the limit plus the marker,
    its first and last line intact and its identity recorded in the marker. A
    dry run reports the same row without touching the file.

    The bound writes the head, marker and tail to a temporary file in the same
    directory and replaces the original with it, so a failure before the
    replace leaves the original whole rather than half written.
    """
    size = path.stat().st_size
    row: dict[str, Any] = {
        "path": str(path),
        "size": size,
        "action": "bound",
        "bounded": False,
        "binary": False,
    }
    if _run_file_is_binary(path, mode):
        row["action"] = "reported"
        row["binary"] = True
        return row
    from reckon.project_state import _sha256_path

    digest = _sha256_path(path)
    row["original_sha256"] = digest
    if not apply:
        return row
    half = limit_bytes // 2
    ends = trim_file_ends(path, limit=limit_bytes, head=half, tail=half)
    if ends is None:
        return row
    head, tail = ends
    marker = f"\n[reckon gc: truncated from {size} bytes; sha256 {digest}]\n".encode()
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".reckon-gc-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(head)
            handle.write(marker)
            handle.write(tail)
        os.replace(tmp_name, path)
    except OSError:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise
    row["bounded"] = True
    row["final_size"] = path.stat().st_size
    return row


def bound_run_files(
    directory: Path,
    record: Mapping[str, Any],
    *,
    limit_bytes: int,
    apply: bool,
) -> list[dict[str, Any]]:
    """Bound every over-limit file a promoted run directory and its row name.

    Two sets are read: the files the run directory itself owns, and the gate
    logs the run's own ledger record declares — the latter through
    :func:`reckon.crew.promotion_release._declared_arm_paths`, so a log a
    reviewer cites is bounded the same way as the run's own output even when it
    sits outside the run directory. A path read twice is reported once.

    The bound may rewrite only a regular, singly linked file whose resolved
    path lies inside the run directory: a symlink is decided on ``lstat`` and
    reported rather than followed, a file with more than one hard link is
    reported, and a declared gate log that resolves outside the run directory
    is reported. A file that cannot be bounded — any ``OSError`` from the steps
    that read or replace it — is reported with its error and the walk
    continues, so one file never aborts the whole pass.
    """
    from reckon.crew import promotion_release

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    run_root = directory.resolve()

    def emit(row: dict[str, Any], kind: str) -> None:
        row["run_id"] = directory.name
        row["kind"] = kind
        rows.append(row)

    def consider(path: Path, kind: str) -> None:
        key = os.path.abspath(path)
        if key in seen:
            return
        seen.add(key)
        try:
            st = os.lstat(path)
        except OSError:
            return
        if stat.S_ISLNK(st.st_mode):
            emit(
                _skipped_run_file_row(
                    path, st.st_size, "symlink is never followed or bounded"
                ),
                kind,
            )
            return
        if not stat.S_ISREG(st.st_mode):
            return
        if st.st_size <= limit_bytes:
            return
        if st.st_nlink > 1:
            emit(
                _skipped_run_file_row(
                    path,
                    st.st_size,
                    f"file has {st.st_nlink} hard links",
                ),
                kind,
            )
            return
        # The walk yields only entries under the run directory and never follows
        # a symlinked directory, so a walked run-file is inside by construction;
        # a declared path is supplied by the manifest and may point anywhere, so
        # containment is what stops a declared gate log outside the run
        # directory from being rewritten in place.
        if kind == "gate-log":
            try:
                real = path.resolve()
            except OSError:
                real = None
            if real is None or not real.is_relative_to(run_root):
                emit(
                    _skipped_run_file_row(
                        path,
                        st.st_size,
                        "file resolves outside the run directory",
                    ),
                    kind,
                )
                return
        try:
            row = _bound_run_file(
                path, limit_bytes=limit_bytes, apply=apply, mode=st.st_mode
            )
        except OSError as exc:
            row = _skipped_run_file_row(path, st.st_size, "bounding failed")
            row["error"] = str(exc)
        emit(row, kind)

    for path in _run_directory_captured_files(directory):
        consider(path, "run-file")
    declared = promotion_release._declared_manifest(record)
    for path in promotion_release._declared_arm_paths(declared):
        consider(Path(path), "gate-log")
    return rows


def run_file_limit_bytes(repo_root: Path, project: str | None) -> int:
    """The resolved run-file bound in bytes, from the flight config layers."""
    from reckon import flight

    config = flight.resolve(project, checkout_path=repo_root).config
    return flight.run_file_max_mb(config) * 1024 * 1024


SERVICE_PASS_PATH_ENV = "RECKON_SERVICE_PASS_PATH"  # noqa: S105 - environment key
SERVICE_PASS_BOUND_SECONDS = 1800.0


@contextmanager
def service_pass(*, bound: float = SERVICE_PASS_BOUND_SECONDS) -> Iterator[None]:
    """Hold a declared service's pass boundary until its work completes.

    A reload request prevents another pass from entering. The supervisor can
    then replace the process while the pass lock is free, including when the
    checkout needs a committed image rather than an in-place re-execution.
    Manual commands have no supervisor boundary and proceed normally.
    """
    location = os.environ.get(SERVICE_PASS_PATH_ENV)
    if not location:
        yield
        return
    if bound <= 0:
        raise ValueError("a service pass bound must be positive")
    path = Path(location)
    with (
        path.with_suffix(".pass.registration").open("a+b") as registration,
        path.with_suffix(".pass.lock").open("a+b") as handle,
    ):
        while True:
            fcntl.flock(registration, fcntl.LOCK_EX)
            try:
                if not path.with_suffix(".pass.reload").exists():
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        write_json_atomically(
                            path,
                            {
                                "pid": os.getpid(),
                                "started": time.monotonic(),
                                "bound": bound,
                            },
                        )
                        break
            finally:
                fcntl.flock(registration, fcntl.LOCK_UN)
            time.sleep(SERVICE_POLL_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


# How long one service's in-flight work may hold off a restart. A landing's
# measurement can run for hours on a partition, and the restart that cut one off
# was what made a long measurement restart from nothing on every reload; the
# bound only stops a hung attempt holding the old code forever.
SERVICE_WORK_BOUND_SECONDS = 6 * 3600.0


def publish_service_work(
    started: Sequence[float], *, bound: float = SERVICE_WORK_BOUND_SECONDS
) -> None:
    """Record the work this service has running beyond its pass, or clear it.

    A service such as admission starts promotions on threads that outlive the
    pass that started them, so a free pass lock does not mean the process is
    idle. ``started`` holds the monotonic start of each piece of work still
    running; the supervisor holds a restart while the oldest is within
    ``bound``, the same way it holds one while a pass is.
    """
    location = os.environ.get(SERVICE_PASS_PATH_ENV)
    if not location:
        return
    path = Path(location).with_suffix(".pass.work")
    if not started:
        path.unlink(missing_ok=True)
        return
    write_json_atomically(
        path,
        {
            "pid": os.getpid(),
            "started": min(started),
            "bound": bound,
            "count": len(started),
        },
    )


def _service_work_holds(path: Path, pid: int) -> bool:
    """Whether ``pid`` has published work still running within its bound."""
    try:
        record = json.loads(path.with_suffix(".pass.work").read_text(encoding="utf-8"))
        if int(record["pid"]) != pid or int(record["count"]) <= 0:
            return False
        started = float(record["started"])
        bound = float(record["bound"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return time.monotonic() - started < bound


def service_wrapper_argv(name: str, argv: Sequence[str]) -> list[str]:
    """The command that starts one service copy, taking its lock first.

    The copy runs through this module's service mode, so the lock is taken by
    the same process that becomes the service: it survives the exec and is held
    for exactly the service's life. The supervisor names no service itself --
    the argv is whatever the user's config declared.
    """
    return [
        sys.executable,
        "-m",
        "reckon.crew.fleet_supervisor",
        SERVICE_MODE,
        name,
        *argv,
    ]


@dataclass
class _ServiceState:
    """What the supervisor knows about one declared service.

    ``stamp_leave_reported`` holds the pair of stamps a copy was last left
    running on for an untrusted checkout, so a service this supervisor refuses
    to restart says so once rather than on every adoption.
    """

    argv: list[str]
    memory_limit_bytes: int | None = None
    pid: int | None = None
    owned: bool = False
    delay: float = FIRST_BACKOFF_SECONDS
    next_attempt: float | None = None
    started_at: float | None = None
    last_renewed: float | None = None
    # Whether this copy's lock file was seen while it ran. A copy just started
    # has not created it yet, and that is not a vanished file.
    lock_seen: bool = False
    lock_missing_reported: bool = False
    stamp_leave_reported: tuple[str, str] | None = None
    # The lease held on the published image this copy was started from, while
    # it runs from one. A published image is prunable the moment nothing holds
    # it; the lease is what keeps the code a live service imports from being
    # removed underneath it.
    image_pin: int | None = None
    uncompared_reported: bool = False
    # The published image a replacement is started from, set by the decision
    # that chose one and consumed by the start that follows it.
    start_image: Path | None = None
    code_stamp: str | None = None
    # When a stop could not end this copy, the earliest time a restart for
    # new code is tried again. A copy stuck in uninterruptible I/O can
    # outlive SIGKILL for a long time; retrying at once would hold the
    # service guard through another full stop grace on every pass.
    restart_after: float | None = None
    reload_window: follower_reload.ReloadWindow | None = None


def _checkout_trust_verdict() -> Any:
    """Whether the checkout this module was imported from may be loaded.

    The same probe the followers and the MCP take, so a service is never
    restarted onto a tree those readers refuse, and a tree they refuse leaves
    the running copy alone.
    """
    from reckon import checkout_trust

    return checkout_trust.moved_checkout_is_trustworthy(_checkout_root())


def _unknown_code_stamp() -> str:
    """The reading the identity computation yields when a read did not answer."""
    from reckon import checkout_trust

    return checkout_trust.IDENTITY_UNKNOWN


def _stamp_or_unknown(read: Callable[[], str]) -> str:
    """Read a code identity, or return the unknown reading if the read failed.

    A failed read is the same non-answer as the sentinel: it never on its own
    makes a running copy a restart candidate, so a transient git failure cannot
    turn into a service that is restarted every time the config is read.
    """
    from reckon import checkout_trust

    try:
        return read()
    except (OSError, ValueError, checkout_trust.IdentityReadError):
        return checkout_trust.IDENTITY_UNKNOWN


def _pin_image(image: Path | None) -> int | None:
    """Lease a published image for the life of the copy that imports it.

    A published image is prunable once it ranks past the newest few unless a
    reader holds its lease, so a copy started from one takes the lease itself.
    A lease that cannot be taken is reported and the copy is still started: it
    runs now, and a prune that removes the tree afterwards is the failure the
    report names rather than a start that silently never happened.
    """
    if image is None:
        return None
    from reckon import checkout_trust

    try:
        return checkout_trust.pin_materialized_tree(image)
    except (OSError, RuntimeError) as exc:
        log(f"could not lease published image {image}: {exc}")
        return None


class DeclaredServices:
    """The services a user config declares, run as children of the batch step.

    Each copy leads its own session, so it ends with the allocation and with
    nothing else. Liveness is read from the service's own lock rather than from
    a keepalive: a long tick is the service working, and only an exit is a
    reason to restart. A copy that cannot take its lock exits at once, so a
    reload or a second supervisor never starts a second copy of a service.

    Time enters through ``clock`` so a caller can drive backoff without
    sleeping; the batch step passes its own monotonic clock by default.
    """

    def __init__(
        self,
        runtime: Path,
        environ: Mapping[str, str] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        log_limit: int = SERVICE_LOG_LIMIT_BYTES,
        log_keep: int = SERVICE_LOG_KEEP_BYTES,
        code_stamp: Callable[[], str] | None = None,
        checkout_trust: Callable[[], Any] | None = None,
        stop_grace: float = SERVICE_STOP_GRACE_SECONDS,
    ) -> None:
        self._runtime = runtime
        self._environ = os.environ if environ is None else environ
        self._clock = clock
        self._log_limit = log_limit
        self._log_keep = log_keep
        self._code_stamp = _source_code_stamp if code_stamp is None else code_stamp
        self._checkout_trust = (
            _checkout_trust_verdict if checkout_trust is None else checkout_trust
        )
        self._stop_grace = stop_grace
        self._states: dict[str, _ServiceState] = {}
        self._leases: dict[str, HostLease] = {}
        self._host = _short_hostname()
        self._guard = threading.Lock()

    def _code_stamp_value(self) -> str:
        """The checkout's code identity, or the unknown reading if none was taken."""
        return _stamp_or_unknown(self._code_stamp)

    def _committed_image(self, stamp: str) -> tuple[Path, int] | None:
        """Publish the committed tree a replacement may run from, or None.

        A checkout whose working tree carries uncommitted edits cannot be run
        for its delivered code: those edits belong to whoever is making them,
        and the code a service owes is the committed head's. The published
        image is that head's content, named by the stamp compared here, so a
        replacement started from it carries the committed code and none of the
        working tree's edits.
        """
        from reckon import checkout_trust

        try:
            image, _removed, _kept, pin = checkout_trust.materialize_committed_tree(
                _checkout_root(), stamp
            )
        except (OSError, RuntimeError, ValueError):
            return None
        return image, pin

    def _code_decision(self, name: str, pid: int, state: _ServiceState) -> str:
        """Whether a running copy is adopted, replaced, or left uncompared.

        A copy whose record names the committed head's code is adopted, whatever
        the working tree holds: uncommitted edits are not code this supervisor
        delivers, so they never make a running copy stale. A copy on other code
        is replaced at its pass boundary, with a bounded wait for active work.
        A copy recording no stamp is replaced once, so its code is known from
        then on. Copies without the pass protocol are replaced immediately.

        A replacement is refused when the committed head cannot be loaded for a
        reason other than the working tree's edits -- a probe that could not
        prove the tree imports -- since a refusal describes the committed tree
        itself and no restart can fix that. A copy whose stamp cannot be read at
        all is reported as uncompared rather than adopted, because nothing has
        established that its code is current.
        """
        current = self._code_stamp_value()
        if current == _unknown_code_stamp():
            if not state.uncompared_reported:
                state.uncompared_reported = True
                log(
                    f"declared service {name} (pid {pid}) runs code the "
                    "supervisor cannot compare: the checkout's identity did "
                    "not answer, so the copy is left running uncompared"
                )
            return "uncompared"
        state.uncompared_reported = False
        recorded = recorded_service_stamp(self._runtime, name)
        if recorded:
            state.code_stamp = recorded
        else:
            recorded = state.code_stamp
        state.reload_window = follower_reload.ReloadWindow.for_supervisor(name, pid)
        if state.reload_window is not None and not state.reload_window.due(
            current, publish=False
        ):
            # No replacement follows a window that is not due, so a boundary
            # requested earlier would hold the copy before its next pass with
            # nothing left to release it.
            (self._runtime / f"{name}.pass.reload").unlink(missing_ok=True)
            return "adopt"
        if not recorded or recorded == _unknown_code_stamp():
            if not self._pass_allows_restart(name, pid):
                return "adopt"
            log(
                f"declared service {name} (pid {pid}) records no code stamp; "
                f"restarting it so the code it runs is known "
                f"(checkout reads {current})"
            )
            return "restart"
        if recorded == current:
            (self._runtime / f"{name}.pass.reload").unlink(missing_ok=True)
            return "adopt"
        trust = self._checkout_trust()
        if trust.trusted:
            if not self._pass_allows_restart(name, pid):
                return "adopt"
            log(
                f"declared service {name} (pid {pid}) runs code stamp {recorded} "
                f"while the checkout reads {current}; restarting it on the "
                "checkout's code"
            )
            return "restart"
        if not getattr(trust, "dirty", False):
            (self._runtime / f"{name}.pass.reload").unlink(missing_ok=True)
            if state.stamp_leave_reported != (recorded, current):
                state.stamp_leave_reported = (recorded, current)
                log(
                    f"declared service {name} (pid {pid}) runs code stamp "
                    f"{recorded} while the checkout reads {current}; the "
                    f"checkout is not trusted ({trust.detail}), so the copy "
                    "is left running"
                )
            return "adopt"
        image = self._committed_image(current)
        if image is None:
            (self._runtime / f"{name}.pass.reload").unlink(missing_ok=True)
            if state.stamp_leave_reported != (recorded, current):
                state.stamp_leave_reported = (recorded, current)
                log(
                    f"declared service {name} (pid {pid}) runs code stamp "
                    f"{recorded} while the committed head reads {current}; "
                    "the head's own tree could not be published, so the copy "
                    "is left running"
                )
            return "adopt"
        state.image_pin = image[1]
        state.start_image = image[0]
        if not self._pass_allows_restart(name, pid):
            self._release_image_pin(state)
            state.start_image = None
            return "adopt"
        log(
            f"declared service {name} (pid {pid}) runs code stamp {recorded} "
            f"while the checkout reads {current}; the working tree holds "
            "uncommitted edits, which the replacement does not run, so it is "
            "restarted from the committed tree"
        )
        return "restart"

    def _pass_allows_restart(self, name: str, pid: int) -> bool:
        """Request a boundary and refuse a restart while bounded work owns it."""
        path = self._runtime / f"{name}.pass"
        # Work a pass started on its own threads runs past the pass, so a copy
        # with such work is not idle while its pass lock is free. The restart
        # waits for that work without requesting a boundary: the copy keeps
        # serving passes, starts no new long work once it sees its code moved,
        # and is replaced when the last piece ends.
        if _service_work_holds(path, pid):
            return False
        # A registration must either see this request before entering or hold
        # the pass lock until its work completes, even before its first record.
        path.with_suffix(".pass.reload").touch()
        with (
            path.with_suffix(".pass.registration").open("a+b") as registration,
            path.with_suffix(".pass.lock").open("a+b") as handle,
        ):
            try:
                fcntl.flock(registration, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                    if record["pid"] != pid:
                        return False
                    started = float(record["started"])
                    bound = float(record["bound"])
                except (OSError, ValueError, KeyError, TypeError):
                    # Publication happens under the held pass lock. No record
                    # is not evidence that the registration owner is idle.
                    return False
                if time.monotonic() - started < bound:
                    return False
                log(
                    f"declared service {name} (pid {pid}) pass exceeded "
                    f"its {bound:g}s bound; restarting for new code"
                )
        return True

    def _restart_locked(self, name: str, state: _ServiceState) -> None:
        """Stop the stale copy before starting its replacement on selected code."""
        argv, image = list(state.argv), state.start_image
        memory_limit_bytes = state.memory_limit_bytes
        window = state.reload_window
        if window is not None:
            window = follower_reload.ReloadWindow.for_supervisor(name, state.pid)
            if window is None or not window.due(
                self._code_stamp_value(), publish=False
            ):
                # The copy replaced itself between the decision and this stop,
                # so the boundary this restart requested is withdrawn with it.
                (self._runtime / f"{name}.pass.reload").unlink(missing_ok=True)
                return
        if not self._stop_locked(name):
            # The stale copy is still alive, so it still holds the lock and
            # whatever the service owns. A replacement started beside it
            # would run two copies of a service meant to run once.
            return
        if window is not None:
            window.reloaded(self._code_stamp_value())
        replacement = self._states.setdefault(name, _ServiceState(argv=argv))
        replacement.memory_limit_bytes = memory_limit_bytes
        replacement.start_image = image
        replacement.image_pin = _pin_image(image)
        self._start_or_backoff_locked(name, argv)

    def _start_or_backoff_locked(self, name: str, argv: Sequence[str]) -> None:
        """Start a replacement, or schedule the retry a failed start needs.

        The state was dropped by the stop that preceded this, so a start that
        cannot run leaves the service with no in-memory state at all; the retry
        is what keeps it in the supervisor's view rather than silently gone.
        """
        if self._start_locked(name, argv) is not None:
            return
        state = self._states.setdefault(name, _ServiceState(argv=list(argv)))
        state.next_attempt = self._clock() + state.delay

    def _lease(self, name: str) -> HostLease:
        lease = self._leases.get(name)
        if lease is None:
            lease = HostLease(
                service_lease_directory(self._environ),
                name,
                self._host,
                os.getpid(),
                self._environ.get("FLEET_JOB_ID")
                or self._environ.get("SLURM_JOB_ID", ""),
            )
            self._leases[name] = lease
        return lease

    def reload(self) -> None:
        """Apply the declared services: start newly named, stop removed ones.

        Run at startup and on the verb that re-executes the module. A service
        already running is adopted rather than started again, so an exec does
        not disturb what it runs. A config that cannot be read changes nothing,
        so a half-read file never stops every service.
        """
        declared = _service_declarations(self._environ)
        if declared is None:
            return
        with self._guard:
            for name in list(self._states):
                if name not in declared:
                    self._stop_locked(name)
            for name, declaration in declared.items():
                argv = declaration.argv
                state = self._states.get(name)
                if (
                    state is not None
                    and state.memory_limit_bytes != declaration.memory_limit_bytes
                ):
                    if not self._stop_locked(name):
                        continue
                    state = None
                if state is None:
                    state = _ServiceState(
                        argv=list(argv),
                        memory_limit_bytes=declaration.memory_limit_bytes,
                    )
                    self._states[name] = state
                else:
                    state.argv = list(argv)
                if state.pid is not None or state.next_attempt is not None:
                    continue
                lease = self._lease(name)
                if not lease.claim():
                    holder = lease.holder()
                    if holder is not None:
                        log(
                            f"declared service {name} held by {holder.host} "
                            f"pid {holder.pid} job {holder.job or '?'}"
                        )
                    state.next_attempt = self._clock() + LEASE_RENEW_SECONDS
                    continue
                pid = recorded_service_pid(self._runtime, name)
                if pid is not None and (
                    lock_held(name, self._runtime)
                    or process_runs_service(pid, name, state.argv)
                ):
                    limit = state.memory_limit_bytes
                    if limit is not None:
                        try:
                            _soft, hard = resource.prlimit(pid, resource.RLIMIT_AS)
                            limit_matches = (
                                hard != resource.RLIM_INFINITY and hard <= limit
                            )
                        except (OSError, ValueError):
                            limit_matches = False
                        if not limit_matches:
                            log(
                                f"declared service {name} needs memory_limit_bytes={limit}; restarting"
                            )
                            self._restart_locked(name, state)
                            continue
                    decision = self._code_decision(name, pid, state)
                    if decision == "restart":
                        self._restart_locked(name, state)
                        continue
                    state.pid = pid
                    state.owned = False
                    state.lock_seen = True
                    state.started_at = self._clock()
                    state.last_renewed = self._clock()
                    if decision == "adopt":
                        log(f"declared service {name} already running as pid {pid}")
                    continue
                service_pid_path(self._runtime, name).unlink(missing_ok=True)
                self._start_locked(name, state.argv)

    def start(self, name: str, argv: Sequence[str]) -> int | None:
        """Start one copy of a service through its lock-taking wrapper."""
        with self._guard:
            return self._start_locked(name, argv)

    def _child_environ(self, image: Path | None) -> dict[str, str]:
        """The environment a service copy is started with.

        A copy started from a published image imports the package from that
        image rather than from the checkout's working tree, so uncommitted
        edits in the checkout are never code a service runs. The source root is
        carried so the copy stamps itself with the committed head's identity
        rather than with a content stamp of the image.
        """
        child = dict(self._environ)
        if image is None:
            return child
        existing = child.get("PYTHONPATH", "")
        child["PYTHONPATH"] = str(image) + (os.pathsep + existing if existing else "")
        child["RECKON_FOLLOWER_SOURCE_ROOT"] = str(_checkout_root())
        child["RECKON_FOLLOWER_IMAGE_COMMIT"] = image.name
        return child

    def _release_image_pin(self, state: _ServiceState | None) -> None:
        """Give up a copy's lease on the published image it ran from."""
        if state is None or state.image_pin is None:
            return
        with suppress(OSError):
            os.close(state.image_pin)
        state.image_pin = None

    def _start_locked(self, name: str, argv: Sequence[str]) -> int | None:
        """Spawn the wrapper that takes the lock and becomes the service."""
        if not SAFE_NAME.fullmatch(name or "") or not argv:
            log(f"refused service start: {name!r}")
            return None
        lease = self._lease(name)
        if not lease.claim():
            holder = lease.holder()
            if holder is not None:
                log(
                    f"declared service {name} held by {holder.host} "
                    f"pid {holder.pid} job {holder.job or '?'}"
                )
            return None
        log_path = service_log_directory(self._environ) / f"{name}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        state = self._states.get(name)
        image = state.start_image if state is not None else None
        pass_path = self._runtime / f"{name}.pass"
        if not lock_held(name, self._runtime):
            pass_path.unlink(missing_ok=True)
            pass_path.with_suffix(".pass.reload").unlink(missing_ok=True)
        child_environ = self._child_environ(image)
        child_environ[SERVICE_PASS_PATH_ENV] = str(pass_path)
        child_environ.pop("RECKON_SERVICE_MEMORY_LIMIT_BYTES", None)
        if state is not None and state.memory_limit_bytes is not None:
            child_environ["RECKON_SERVICE_MEMORY_LIMIT_BYTES"] = str(
                state.memory_limit_bytes
            )
        try:
            with open(log_path, "ab") as sink:
                process = subprocess.Popen(
                    service_wrapper_argv(name, list(argv)),
                    env=child_environ,
                    stdin=subprocess.DEVNULL,
                    stdout=sink,
                    stderr=sink,
                    start_new_session=True,
                )
        except OSError as exc:
            lease.release()
            log(f"declared service {name} could not start: {exc}")
            return None
        if state is not None:
            state.start_image = None
        if recorded_service_pid(self._runtime, name) != process.pid:
            write_service_pid(
                self._runtime,
                name,
                process.pid,
                _lock_inode(self._runtime, name)
                or recorded_service_lock_inode(self._runtime, name),
                str(image.name) if image is not None else self._code_stamp_value(),
            )
        log(f"declared service {name} started as pid {process.pid}")
        state = self._states.get(name)
        if state is None:
            state = _ServiceState(argv=list(argv))
            self._states[name] = state
        state.argv = list(argv)
        state.pid = process.pid
        state.owned = True
        state.lock_seen = _lock_inode(self._runtime, name) is not None
        state.lock_missing_reported = False
        state.started_at = self._clock()
        state.last_renewed = self._clock()
        state.next_attempt = None
        state.code_stamp = recorded_service_stamp(self._runtime, name)
        return process.pid

    def stop(self, name: str) -> None:
        """Stop one service by the pid recorded for it, if it is running."""
        with self._guard:
            self._stop_locked(name)

    def stop_all(self) -> None:
        """Stop every service this supervisor is running, and wait for each end.

        The stop path of the reader: what it started does not outlive it. Each
        name is stopped by its recorded pid, the same way a reload stops one the
        config no longer declares, and the guard is held across the sweep so the
        supervision thread cannot restart a copy between two stops.
        """
        with self._guard:
            for name in list(self._states):
                self._stop_locked(name)

    def _stop_locked(self, name: str) -> bool:
        """Signal the recorded pid, and wait for the service to end.

        Returns whether no copy is left running. A copy that outlives
        SIGKILL is put back under supervision, with its lease kept, so it
        stays visible and nothing is started beside it.

        Nothing is signalled unless the service's lock is held: a recorded pid
        whose process has already gone names nothing this supervisor started,
        and the lock frees only when the service ends. A copy that does not
        end within the grace is killed, still by that pid and never by pattern.
        """
        state = self._states.pop(name, None)
        self._release_image_pin(state)
        lease = self._leases.pop(name, None)
        pid_path = service_pid_path(self._runtime, name)
        pid = state.pid if state is not None else None
        argv = state.argv if state is not None else None
        if pid is None:
            pid = recorded_service_pid(self._runtime, name)
        running = lock_held(name, self._runtime) or (
            pid is not None
            and argv is not None
            and process_runs_service(pid, name, argv)
        )
        if not running:
            pid_path.unlink(missing_ok=True)
            if lease is not None:
                lease.release()
            return True
        if pid is None:
            log(f"declared service {name} runs with no recorded pid; not stopped")
            return False
        log(f"stopping declared service {name} (pid {pid})")
        signal_worker(pid, signal.SIGTERM, reason="fleet-service-stop")
        deadline = time.monotonic() + self._stop_grace
        while lock_held(name, self._runtime) or (
            argv is not None and process_runs_service(pid, name, argv)
        ):
            if time.monotonic() >= deadline:
                log(f"declared service {name} did not stop; killing pid {pid}")
                signal_worker(pid, signal.SIGKILL, reason="fleet-service-stop")
                for holder in service_lock_holders(name, self._runtime):
                    if holder in (pid, os.getpid()):
                        continue
                    shown = " ".join(process_cmdline(holder) or ["?"])[:200]
                    log(
                        f"declared service {name} lock is held by pid {holder}, "
                        f"not the recorded copy ({shown}); killing it"
                    )
                    signal_worker(holder, signal.SIGKILL, reason="fleet-service-stop")
                # A killed copy still holds its lock and answers to its pid
                # until the kernel has run it down. Nothing is started beside
                # it: a replacement that found the old copy alive would be
                # refused by a lease or by the lock, and the refusal would be
                # read as a start failure rather than as a stop still settling.
                deadline = time.monotonic() + self._stop_grace
                while lock_held(name, self._runtime) or (
                    argv is not None and process_runs_service(pid, name, argv)
                ):
                    if time.monotonic() >= deadline:
                        log(
                            f"declared service {name} (pid {pid}) is still "
                            "running after SIGKILL; no replacement is started "
                            "while it lives"
                        )
                        self._collect_locked(pid)
                        if state is not None:
                            state.restart_after = (
                                self._clock() + STUCK_STOP_RETRY_SECONDS
                            )
                            self._states[name] = state
                        if lease is not None:
                            self._leases[name] = lease
                        return False
                    time.sleep(SERVICE_POLL_SECONDS)
                break
            time.sleep(SERVICE_POLL_SECONDS)
        self._collect_locked(pid)
        pid_path.unlink(missing_ok=True)
        if lease is not None:
            lease.release()
        return True

    def _collect_locked(self, pid: int) -> None:
        """Collect a child this image started, so it leaves no dead slot."""
        for _ in range(20):
            try:
                reaped, _status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                return
            if reaped == pid:
                return
            time.sleep(SERVICE_POLL_SECONDS)

    def supervise_once(self, now: float | None = None) -> None:
        """Re-check every service once: restart what exited, trim its log.

        An exited copy follows its backoff. A stale copy moves to new code at
        its pass boundary, or when that pass's declared bound expires.
        """
        now = self._clock() if now is None else now
        with self._guard:
            states = list(self._states.items())
            cmdlines = all_process_cmdlines() if states else {}
            for name, state in states:
                self._stop_extra_copies(name, state, cmdlines)
                lease = self._leases.get(name)
                if (
                    state.pid is not None
                    and lease is not None
                    and (
                        state.last_renewed is None
                        or now - state.last_renewed >= LEASE_RENEW_SECONDS
                    )
                ):
                    if not lease.renew():
                        log(f"declared service {name} lost its shared lease; stopping")
                        self._stop_locked(name)
                        continue
                    state.last_renewed = now
                log_path = service_log_directory(self._environ) / f"{name}.log"
                trim_service_log(log_path, limit=self._log_limit, keep=self._log_keep)
                if state.pid is not None and self._alive(name, state):
                    if state.restart_after is not None and now < state.restart_after:
                        continue
                    if self._code_decision(name, state.pid, state) == "restart":
                        self._restart_locked(name, state)
                    continue
                if state.pid is not None and not self._alive(name, state):
                    ran = (
                        now - state.started_at if state.started_at is not None else 0.0
                    )
                    delay, following = next_backoff(state.delay, ran)
                    state.delay = following
                    state.pid = None
                    state.owned = False
                    state.started_at = None
                    state.last_renewed = None
                    if lease is not None:
                        lease.release()
                    state.next_attempt = now + delay
                    bound = (
                        f"; memory_limit_bytes={state.memory_limit_bytes} "
                        "(per-process address space, not an aggregate child-tree limit)"
                        if state.memory_limit_bytes is not None
                        else ""
                    )
                    log(
                        f"declared service {name} exited; restart in {delay:.0f}s{bound}"
                    )
                if state.next_attempt is not None and now >= state.next_attempt:
                    state.next_attempt = None
                    if self._start_locked(name, state.argv) is None:
                        delay, following = next_backoff(state.delay, 0.0)
                        state.delay = following
                        state.next_attempt = now + delay

    def supervise_loop(self, stop: threading.Event) -> None:
        """Tick until told to stop, so a service that exits comes back."""
        while not stop.wait(SUPERVISION_TICK_SECONDS):
            self.supervise_once()

    def _alive(self, name: str, state: _ServiceState) -> bool:
        """Whether a copy of the service is still running.

        A child this image started is checked by waitpid, which also collects
        it. A recorded pid whose command line is this service's is alive whatever
        the lock file says: the lock is held on an inode, and a lock path that
        was removed while the copy ran is not an ended service. A lock that is
        merely free is therefore never read as an exit until the process is gone
        too, which is what keeps a vanished file from starting a second copy.
        """
        pid = state.pid
        if pid is None:
            return False
        if state.owned:
            try:
                reaped, _status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass
            else:
                if reaped == pid:
                    return False
                if reaped == 0:
                    self._recorded_process_runs(name, state)
                    return True
        if self._recorded_process_runs(name, state):
            return True
        return lock_held(name, self._runtime)

    def _recorded_process_runs(self, name: str, state: _ServiceState) -> bool:
        """Whether the recorded pid is this service, and report a vanished lock.

        The lock file is checked only to report it: a path that was seen and has
        since gone is recorded as an alert naming the service once per
        disappearance, and the running copy is kept rather than restarted. A
        copy that has not created its lock file yet reports nothing.
        """
        pid = state.pid
        if pid is None:
            return False
        if not process_runs_service(pid, name, state.argv):
            return False
        lock_path = service_lock_path(self._runtime, name)
        if lock_path.exists():
            state.lock_seen = True
            state.lock_missing_reported = False
            return True
        if not state.lock_seen or state.lock_missing_reported:
            return True
        state.lock_missing_reported = True
        alert(
            f"{_utc_now()} declared service {name} (pid {pid}) is still "
            f"running but its lock file {lock_path} has vanished; the "
            "running copy is kept and no second copy is started",
            self._environ,
        )
        return True

    def _stop_extra_copies(
        self, name: str, state: _ServiceState, cmdlines: Mapping[int, list[str]]
    ) -> None:
        """Stop every copy of the service but the recorded one, by pid.

        The list is logged before anything is signalled, so a reader can see
        what was chosen and what was spared. The recorded copy is kept even when
        it is not first in the list, and an unrecognised listing changes nothing.
        """
        expected = {tuple(state.argv), tuple(service_wrapper_argv(name, state.argv))}
        # A second declared service may share this argv, and its own copy is not
        # a duplicate of this one.
        peers = {
            recorded_service_pid(self._runtime, other)
            for other in self._states
            if other != name
        }
        copies = sorted(
            pid
            for pid, cmdline in cmdlines.items()
            if tuple(cmdline) in expected and pid not in peers
        )
        if len(copies) <= 1:
            return
        recorded = (
            state.pid
            if state.pid is not None
            else recorded_service_pid(self._runtime, name)
        )
        keep = recorded if recorded in copies else copies[0]
        extra = [pid for pid in copies if pid != keep]
        log(
            f"declared service {name} has {len(copies)} copies {copies}; "
            f"keeping pid {keep}; stopping {extra}"
        )
        for pid in extra:
            self._stop_duplicate(name, state.argv, pid)

    def _stop_duplicate(self, name: str, argv: Sequence[str], pid: int) -> None:
        """Signal one extra copy and wait for it to end, by that pid only."""
        signal_worker(pid, signal.SIGTERM, reason="fleet-service-duplicate")
        deadline = time.monotonic() + SERVICE_STOP_GRACE_SECONDS
        while process_runs_service(pid, name, argv):
            if time.monotonic() >= deadline:
                log(f"extra copy of declared service {name} (pid {pid}) did not stop")
                signal_worker(pid, signal.SIGKILL, reason="fleet-service-duplicate")
                break
            time.sleep(SERVICE_POLL_SECONDS)


def run_declared_service(
    name: str, argv: Sequence[str], environ: Mapping[str, str] | None = None
) -> int:
    """Become one copy of a declared service, unless a copy already runs.

    The copy holds an exclusive lock in the runtime directory for its whole
    life -- the same lock the supervisor probes to know that the service is up.
    A copy that cannot take it exits at once, so a reload or a second
    supervisor never starts a second copy. The lock is held on a descriptor
    that survives the exec, and the kernel drops it when the service ends.
    """
    environ = os.environ if environ is None else environ
    if not SAFE_NAME.fullmatch(name or "") or not argv:
        log(f"refused declared service: {name!r}")
        return 2
    runtime = runtime_directory(environ)
    runtime.mkdir(parents=True, exist_ok=True)
    lock_path = runtime / f"{name}{SERVICE_LOCK_SUFFIX}"
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log(f"declared service {name} already running; this copy exits")
        os.close(descriptor)
        return 1
    os.set_inheritable(descriptor, True)
    # The service takes its place in the job's OOM ordering before it becomes
    # the service, because exec keeps the adjustment: the kernel then reaches
    # for a worker, at a strictly higher score, before this process. The log
    # line names what the kernel actually applied, since an unprivileged fleet
    # can only raise an adjustment and the write falls back to the inherited
    # value in that case.
    oom_priority.claim_service()
    log(f"declared service {name} starts at {oom_priority.describe()}")
    # The copy records the code it is about to become, beside the pid that
    # names it, so a supervisor adopting this copy can tell whether it carries
    # the checkout's code. This write is the authoritative one: it happens in
    # the process that is the service.
    write_service_pid(
        runtime,
        name,
        os.getpid(),
        os.fstat(descriptor).st_ino,
        _stamp_or_unknown(_source_code_stamp),
    )
    requested_limit = environ.get("RECKON_SERVICE_MEMORY_LIMIT_BYTES")
    if requested_limit is not None:
        try:
            limit = int(requested_limit)
            if limit <= 0 or limit > sys.maxsize:
                raise ValueError("memory limit must be a positive integer")  # noqa: TRY301 - reject before applying a process limit
            _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
            applied = limit if hard == resource.RLIM_INFINITY else min(limit, hard)
            resource.setrlimit(resource.RLIMIT_AS, (applied, applied))
        except (OSError, ValueError, OverflowError) as exc:
            log(
                f"refused service {name}: cannot apply memory_limit_bytes={requested_limit}: {exc}"
            )
            os.close(descriptor)
            return 2
        log(
            f"declared service {name} memory_limit_bytes={applied} "
            "(per-process address space, not an aggregate child-tree limit)"
        )
    os.execvp(argv[0], list(argv))  # noqa: S606 - replaces this image, no shell
    raise AssertionError("execvp returned")


def session_running(name: str, environ: Mapping[str, str] | None = None) -> bool:
    """Whether a live zellij server already serves ``name``.

    A listed ``EXITED`` server is not running: zellij keeps exited sessions in
    ``list-sessions`` output, so a name whose only server has exited must be
    started afresh rather than reported as already up.
    """
    try:
        result = subprocess.run(
            ["zellij", "list-sessions", "--no-formatting"],
            capture_output=True,
            text=True,
            check=False,
            env=None if environ is None else dict(environ),
            timeout=ZELLIJ_QUERY_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    for line in result.stdout.splitlines():
        if "EXITED" in line:
            continue
        fields = line.split()
        if fields and fields[0] == name:
            return True
    return False


def tab_names(name: str, environ: Mapping[str, str] | None = None) -> list[str]:
    """The names of a session's tabs, read without attaching a client.

    ``zellij action`` targets the session named by ``ZELLIJ_SESSION_NAME``, so
    this runs from the batch step where no client exists to inherit a session
    from. An unreadable or absent answer is an empty list rather than an error:
    the caller waits on the names appearing, and a probe that cannot see them
    is the same reading as a session that has none yet.
    """
    child_environ = dict(os.environ if environ is None else environ)
    child_environ["ZELLIJ_SESSION_NAME"] = name
    try:
        result = subprocess.run(
            ["zellij", "action", "query-tab-names"],
            capture_output=True,
            text=True,
            check=False,
            env=child_environ,
            timeout=ZELLIJ_QUERY_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _wait_for_tab_names(
    name: str,
    environ: Mapping[str, str] | None = None,
    *,
    settle: float = TAB_SETTLE_SECONDS,
    timeout: float = TAB_WAIT_SECONDS,
) -> list[str]:
    """Wait until the tab list has been quiet for a settle window.

    A layout's tabs appear one at a time, roughly 1.5 s apart on the recording
    this behaviour is drawn from, so a list read twice one poll apart can be
    equal while the layout still has tabs to create. The list must therefore be
    non-empty and unchanged for a settle window longer than that spacing before
    the layout is treated as applied. The whole wait is bounded, so a layout
    whose tabs never appear cannot hold the batch step's reader open.
    """
    deadline = time.monotonic() + timeout
    settled_at: float | None = None
    previous: list[str] = []
    while True:
        names = tab_names(name, environ)
        now = time.monotonic()
        if names != previous:
            previous = names
            settled_at = now if names else None
        elif settled_at is not None and now - settled_at >= settle:
            return names
        if now >= deadline:
            return names
        time.sleep(TAB_POLL_SECONDS)


def _drain_pty(fd: int) -> None:
    """Discard what the sized client writes, so a full pty buffer cannot block it."""
    with suppress(OSError):
        while os.read(fd, 65536):
            pass


def _set_pty_size(fd: int, columns: int, rows: int) -> tuple[int, int]:
    """Set a pty's window size and read it back, so the applied size is known.

    The read-back is what the kernel holds for the terminal the client will use,
    which is what the sizing depends on. Reporting the numbers that were asked
    for would state the size this meant to set whether or not it took effect.
    """
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
    applied_rows, applied_columns = struct.unpack(
        "HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, bytes(8))
    )[:2]
    return applied_columns, applied_rows


def _detach_client(
    client: subprocess.Popen, *, grace: float = DETACH_GRACE_SECONDS
) -> int | None:
    """Take the sized client off the session, and report how it ended.

    The status is read after the wait rather than inferred from having called
    this function, so a caller reports that the client has gone rather than that
    it was asked to go. It is ``None`` only if the client outlived both the
    terminate and the kill, which a caller should treat as a detach that did not
    happen.
    """
    if client.poll() is None:
        client.terminate()
        try:
            client.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            client.kill()
            with suppress(subprocess.TimeoutExpired):
                client.wait(timeout=grace)
    return client.poll()


def size_tabs_with_a_client(
    name: str,
    environ: Mapping[str, str] | None = None,
    *,
    columns: int = SIZED_CLIENT_COLUMNS,
    rows: int = SIZED_CLIENT_ROWS,
) -> list[str]:
    """Give a headless session's tabs a size by attaching one client briefly.

    zellij 0.45 sizes every tab from the client that created it, so a session
    created with ``attach --create-background`` and a multi-tab layout has tabs
    it cannot lay out: the server logs "Not enough room for panes" for each one,
    and the first client to attach afterwards panics it. Attaching one client on
    a pty of a fixed size while the layout's tabs are created gives every tab a
    size, and detaching it leaves the session headless again. The tab names are
    read back through a second channel, so a caller learns what the session
    holds without holding a client open on it.

    The client's own terminal is a pty this function owns, so its detach is its
    termination rather than a keystroke the session's keybindings would have to
    be trusted to honour. The pty's size is read back after it is set, so what
    the log reports is the size the tabs were laid out in.
    """
    child_environ = dict(os.environ if environ is None else environ)
    child_environ.pop("ZELLIJ_SESSION_NAME", None)
    master, slave = pty.openpty()
    columns, rows = _set_pty_size(slave, columns, rows)
    try:
        client = subprocess.Popen(
            ["zellij", "attach", name],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
            env=child_environ,
        )
    except BaseException:
        os.close(slave)
        os.close(master)
        raise
    os.close(slave)
    threading.Thread(target=_drain_pty, args=(master,), daemon=True).start()
    log(f"sized client attached to {name} on a {columns}x{rows} pty")
    names: list[str] = []
    status: int | None = None
    try:
        names = _wait_for_tab_names(name, child_environ)
    finally:
        status = _detach_client(client)
        with suppress(OSError):
            os.close(master)
    log(f"sized client detached from {name} (exit {status}); {len(names)} tabs")
    return names


def start_session(
    name: str,
    layout: str,
    runtime: Path,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Start a zellij server for ``name`` unless one is already running."""
    if not SAFE_NAME.fullmatch(name or ""):
        log(f"refused session name: {name}")
        return 1
    if layout and not SAFE_NAME.fullmatch(layout):
        log(f"refused layout: {layout}")
        return 1
    if session_running(name, environ):
        log(f"session {name} already running")
        return 0
    child_environ = dict(os.environ if environ is None else environ)
    try:
        scratch = session_scratch_sample(child_environ)
        if scratch["total_bytes"] >= scratch["disk_share_bytes"]:
            log(f"refused session {name}: scratch reached its configured disk share")
            return 1
        child_environ["TMPDIR"] = str(prepare_session_tmp(child_environ, name))
    except (OSError, ValueError, TimeoutError) as exc:
        log(f"refused session {name}: {exc}")
        return 1
    suffix = f" with layout {layout}" if layout else ""
    log(f"starting zellij session {name}{suffix}")
    argv = ["zellij"]
    if layout:
        argv += ["--layout", layout]
    argv += ["attach", "--create-background"]
    if str((environ or os.environ).get(FORCE_RUN_ENV, "1")).lower() not in _OFF:
        argv.append("--force-run-commands")
    argv += ["--create", name]
    with open(runtime / START_LOG_NAME, "ab") as started:
        try:
            result = subprocess.run(
                argv,
                cwd=str(Path.home()),
                stdout=started,
                stderr=started,
                check=False,
                env=child_environ,
                timeout=ZELLIJ_CREATE_SECONDS,
            )
        except subprocess.TimeoutExpired:
            log(
                f"zellij start for {name} did not return in {ZELLIJ_CREATE_SECONDS:.0f}s"
            )
            return 1
    if result.returncode != 0:
        log(f"zellij start failed for {name}")
        return 1
    size_tabs_with_a_client(name, child_environ)
    return 0


def _spawn_environment(
    spec: Mapping[str, Any], environ: Mapping[str, str]
) -> dict[str, str]:
    """The environment to start the spec's argv with.

    The batch step's own environment is the base, and the spec's carried
    ``environment`` is applied over it. A dispatch resolves the run it starts
    through reckon's crew home, so a supervisor started under the batch step's
    home rather than the dispatcher's finds no run and exits at once -- after
    the spawn has been acknowledged, which is the defect this carries the
    environment to close. A spec whose carried environment is not a mapping, or
    whose entries are not name/string pairs, is refused rather than passed on,
    so a malformed spec cannot smuggle a value the child would misread.
    """
    child = dict(environ)
    carried = spec.get("environment")
    if carried is None:
        return child
    if not isinstance(carried, Mapping):
        raise TypeError(
            f"supervisor spec environment is {type(carried).__name__}, not a mapping"
        )
    for name, value in carried.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise TypeError(
                f"supervisor spec environment entry {name!r} is not a string pair"
            )
        child[name] = value
    return child


def spawn_supervisor(
    run_id: str,
    spec_path: str,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run the spec's argv as this batch step's own detached child.

    The child leads its own session and process group, mirroring the per-run
    supervisor the dispatcher would otherwise fork: one group signal reaches the
    worker beneath it, while the ending of a session step cannot, so the run
    outlives the coordinator that asked for the dispatch.

    The child starts with this batch step's environment overlaid by the spec's
    carried ``environment``, so a supervisor dispatched with a non-default crew
    home resolves the run under that home rather than this step's own.

    The acknowledgement is written only after the child exists, so a reader that
    finds ``spawned.json`` is reading the pid of a process that was started
    rather than an intention to start one.
    """
    environ = os.environ if environ is None else environ
    spec_file = Path(spec_path)
    spec = json.loads(spec_file.read_text(encoding="utf-8"))
    if not isinstance(spec, Mapping):
        raise TypeError(f"supervisor spec {spec_path!r} is not a mapping")
    argv = [str(argument) for argument in spec["argv"]]
    run_directory = Path(str(spec.get("run_directory") or spec_file.parent))
    child_environ = _spawn_environment(spec, environ)
    with open(run_directory / SUPERVISOR_STDERR_NAME, "ab") as errors:
        process = subprocess.Popen(
            argv,
            cwd=spec.get("cwd") or None,
            env=child_environ,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=errors,
            start_new_session=True,
        )
    record = {"pid": process.pid, "started_at": _utc_now()}
    _write_json(run_directory / SPAWNED_RECORD_NAME, record)
    log(f"spawned supervisor for {run_id} as pid {process.pid}")
    return record


@dataclass(frozen=True)
class Request:
    """One parsed request line: the verb and the fields after it."""

    verb: str
    fields: tuple[str, ...]


def parse_request(line: str) -> Request:
    """Split a request line on whitespace into its verb and fields."""
    fields = line.split()
    if not fields:
        return Request("", ())
    return Request(fields[0], tuple(fields[1:]))


def _reexec(exec_: Any, *, standby: bool = False) -> None:
    """Replace this image with a fresh copy, so a fix to the module takes hold.

    A standby reader retains standby across the replacement, so a reload before
    promotion cannot publish the fleet record or start declared services.
    """
    argv = [sys.executable, "-m", "reckon.crew.fleet_supervisor"]
    if standby:
        argv.append("--standby")
    exec_(argv[0], argv)


def _checkout_root() -> Path:
    """The checkout that supplied this imported package."""
    return Path(__file__).resolve().parents[2]


def _source_code_stamp() -> str:
    """The cheap half of the moved-code question: the checkout's code identity.

    One reading of git's own answer for the package, with no trust test behind
    it, so a loop can ask it on every pass. It is the same identity
    :func:`reckon.served_code.moved_checkout` compares, which is what lets the
    trust test be deferred to the moment the two differ.
    """
    from reckon import checkout_trust

    return checkout_trust.source_code_identity(_checkout_root() / "reckon")


def moved_checkout_action(verdict: Any, *, tree_dirty: bool) -> str:
    """What a moved committed head asks of this image and its services.

    A loadable tree is re-executed onto. A tree this image may not load still
    leaves a duty when the only thing wrong with it is the working tree's
    uncommitted edits: those edits are not the committed head, so the declared
    services can be restarted from a published image of the same head while
    this image keeps running. Any other refusal leaves everything as it is,
    because the committed tree itself is what could not be loaded.
    """
    if not getattr(verdict, "moved", False):
        return "none"
    if getattr(verdict, "trusted", False):
        return "reexec"
    if tree_dirty:
        return "service-reload"
    return "leave"


def _moved_checkout(running_stamp: str) -> served_code.MovedCheckout:
    """Whether the checkout's code moved off this image, and whether it may load.

    The decision is the one the served-code path already makes, so the
    supervisor, the followers and the MCP server agree on what a moved tree is
    and on which moved trees are fit to run.
    """
    from reckon import served_code

    return served_code.moved_checkout(
        root=_checkout_root(), running_stamp=running_stamp
    )


def _run_session_copy(name: str, layout: str, environ: Mapping[str, str] | None) -> int:
    """Start a session through a fresh copy of this module, bounded.

    The copy leads its own process group, so a copy that outlives
    :data:`SESSION_START_SECONDS` is stopped together with the zellij call it
    is blocked on: SIGTERM first, which the copy turns into an ordinary exit so
    its sizing client is detached, then SIGKILL for whatever remains. A zellij
    server the copy created leads a session of its own and is not in the group.
    """
    argv = [sys.executable, "-m", "reckon.crew.fleet_supervisor", START_MODE, name]
    if layout:
        argv.append(layout)
    process = subprocess.Popen(
        argv,
        env=None if environ is None else dict(environ),
        start_new_session=True,
    )
    try:
        return process.wait(timeout=SESSION_START_SECONDS)
    except subprocess.TimeoutExpired:
        log(
            f"session start for {name} outlived {SESSION_START_SECONDS:.0f}s "
            "and was stopped"
        )
        with suppress(ProcessLookupError):
            signal_worker(process.pid, signal.SIGTERM, reason="session-start-timeout")
        try:
            process.wait(timeout=DETACH_GRACE_SECONDS * 2)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                signal_worker(
                    process.pid, signal.SIGKILL, reason="session-start-timeout"
                )
            process.wait()
        return 1


class StationProcess:
    """Keep one station on this worker node for the batch step's lifetime."""

    def __init__(
        self,
        runtime: Path,
        environ: Mapping[str, str] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.runtime = runtime
        self.environ = os.environ if environ is None else environ
        self.clock = clock
        self.process: subprocess.Popen[bytes] | None = None
        self.next_attempt = 0.0

    def ensure(self) -> None:
        """Spawn once when the node's lease names no live station."""
        if self.process is not None and self.process.poll() is None:
            return
        if self.clock() < self.next_attempt:
            return
        from reckon.crew.dispatch_watch import session_host_runtime_candidate

        root, source = session_host_runtime_candidate(environ=self.environ)
        if root is None or source == "scratch":
            log("station has no shared node-local runtime root")
            self.next_attempt = self.clock() + LEASE_RENEW_SECONDS
            return
        lease = HostLease(
            root,
            "station",
            local_host(),
            os.getpid(),
            self.environ.get("SLURM_JOB_ID", ""),
        )
        holder = lease.holder()
        if holder is not None and holder.host == lease.owner.host:
            try:
                os.kill(holder.pid, 0)
            except ProcessLookupError:
                if not lease.release_holder(holder):
                    return
            except PermissionError:
                return
            else:
                return
        elif holder is not None:
            return
        launcher = (
            "import sys; "
            f"sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r}); "
            "from reckon.cli import main; main()"
        )
        log_path = service_log_directory(self.environ) / "station.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("ab") as sink:
            self.process = subprocess.Popen(
                [sys.executable, "-c", launcher, "crew", "station"],
                env=dict(self.environ),
                stdin=subprocess.DEVNULL,
                stdout=sink,
                stderr=sink,
                start_new_session=True,
            )
        self.next_attempt = self.clock() + LEASE_RENEW_SECONDS
        log(f"station started as pid {self.process.pid}")

    def stop(self) -> None:
        """End only the station this batch step started."""
        if self.process is None or self.process.poll() is not None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=DETACH_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


def _mark_allocation_lifetime(environ: Mapping[str, str], name: str) -> None:
    """Tell the shell holder about explicit retirement or standby promotion."""
    directory = environ.get("FLEET_LIFETIME_DIRECTORY")
    if directory:
        (Path(directory) / name).touch()


def handle_line(
    line: str,
    runtime: Path,
    environ: Mapping[str, str] | None = None,
    exec_: Any = os.execv,
    services: DeclaredServices | None = None,
    *,
    station_process: StationProcess | None = None,
    standby: bool = False,
    promote: Callable[[], None] | None = None,
) -> bool:
    """Act on one request line; a line this reader cannot act on is logged only.

    Returns whether the reader keeps reading requests. Only the ``stop`` verb
    returns False, so the loop ends when it is asked to rather than on any line
    the reader could not act on.
    """
    request = parse_request(line)
    if request.verb == "session":
        layout = request.fields[1] if len(request.fields) > 1 else ""
        _run_session_copy(request.fields[0] if request.fields else "", layout, environ)
    elif request.verb == "station" and not request.fields:
        if station_process is not None and not standby:
            station_process.ensure()
    elif request.verb == "ready" and len(request.fields) == 1:
        token = request.fields[0]
        if re.fullmatch(r"[0-9a-f]{32}", token):
            source = os.environ if environ is None else environ
            _write_json(
                state_directory(source) / "migration" / f"ready-{token}.json",
                {
                    "job_id": source.get("SLURM_JOB_ID", ""),
                    "node": _short_hostname(),
                    "runtime_dir": str(runtime),
                    "standby": standby,
                    "ready_at": _utc_now(),
                },
            )
        else:
            log("invalid ready request token")
    elif request.verb == "reload":
        if services is not None and not standby:
            services.reload()
        log("reloading")
        _reexec(exec_, standby=standby)
    elif request.verb == "promote" and not request.fields:
        if promote is not None:
            promote()
    elif request.verb == "spawn" and len(request.fields) == 2:
        run_id, spec_path = request.fields
        try:
            spawn_supervisor(run_id, spec_path, environ)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log(f"spawn failed for {run_id}: {type(exc).__name__}: {exc}")
    elif request.verb == "stop":
        _mark_allocation_lifetime(os.environ if environ is None else environ, "stop")
        log("stopping")
        return False
    elif request.verb == "":
        return True
    else:
        log(f"unknown request: {line.strip()}")
    return True


def _reap_finished_children() -> None:
    """Collect any exited child so a long-lived reader holds no dead slot.

    The spawned supervisor is this batch step's child and exits once the run it
    holds is over; without this the reader, whose whole life is a read loop,
    would hold one process-table slot per completed run. It is called on the
    reader's own interval, so a child that exits while the FIFO is idle is
    collected without a request arriving to prompt it. It never runs during a
    synchronous child wait, so it cannot race the session copy's own collection.
    """
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


def readable_within(descriptor: int, timeout: float) -> bool:
    """Whether the descriptor has a line ready within the bound.

    The request loop waits here instead of in a blocking read, so the interval
    on which it can collect an exited child is bounded even when no request
    arrives. A descriptor the wait cannot watch reads as not ready, so a
    failure to wait is never mistaken for a request.
    """
    try:
        ready, _, _ = select.select([descriptor], [], [], timeout)
    except (OSError, ValueError):
        return False
    return bool(ready)


def serve(
    environ: MutableMapping[str, str] | None = None,
    *,
    exec_: Any = os.execv,
    standby: bool = False,
    code_stamp: Callable[[], str] | None = None,
    moved_checkout: Callable[[str], Any] | None = None,
    tree_dirty: Callable[[], bool] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Read requests from the FIFO until the batch step ends.

    Nothing here terminates the loop: the batch step is meant to outlive every
    session on the node, so the loop ends only when the allocation does, when a
    ``reload`` replaces this image, or when this loop's own stamp comparison
    finds the checkout has moved onto code this image does not carry.

    ``code_stamp`` and ``moved_checkout`` default to the cheap code identity and
    the moved-checkout decision the served-code path already makes; both enter
    by argument, with ``clock``, so a caller can drive them against a temporary
    checkout.
    """
    from reckon import checkout_trust

    code_stamp = _source_code_stamp if code_stamp is None else code_stamp
    moved_checkout = _moved_checkout if moved_checkout is None else moved_checkout
    if tree_dirty is None:

        def tree_dirty() -> bool:
            from reckon import checkout_trust

            dirty, _detail = checkout_trust.tracked_reckon_tree_is_dirty(
                _checkout_root()
            )
            return dirty

    environ = os.environ if environ is None else environ
    strip_inherited_variables(environ)
    apply_task_ceiling(environ)
    runtime = prepare_runtime(environ)
    remove_stale_session_tmp(environ)
    state_directory(environ).mkdir(parents=True, exist_ok=True)
    announce_requeue(environ)
    # A standby that is a restart of the job the record names has no migration
    # left to hold for, so it takes the fleet rather than standing by.
    resuming = standby and restarted_own_job(environ)
    is_standby = standby
    superseded_by = None if standby else superseding_job(environ)
    if superseded_by:
        is_standby = True
    if not is_standby:
        publish_record(runtime, environ)
        _mark_allocation_lifetime(environ, "active")
        reserve_fleet_projects(environ)
    fifo = runtime / REQUEST_FIFO_NAME
    with suppress(FileNotFoundError):
        fifo.unlink()
    os.mkfifo(fifo, 0o600)
    # Open the read end immediately so writers can connect during startup.
    descriptor = os.open(fifo, os.O_RDWR)
    log(
        f"fleet supervisor on {_short_hostname()}, "
        f"job {environ.get('SLURM_JOB_ID') or '?'}, runtime {runtime}"
    )
    start_health_sampler(environ)
    services = DeclaredServices(runtime, environ)
    station_process = StationProcess(runtime, environ)

    def stand_down(other: str) -> None:
        nonlocal is_standby
        is_standby = True
        log(
            f"the fleet record names running job {other}; this supervisor "
            "stands by and stops its declared services instead of "
            "republishing its own record"
        )
        station_process.stop()
        services.stop_all()
        for name in declared_services(environ) or {}:
            services.stop(name)

    if superseded_by:
        stand_down(superseded_by)

    def promote() -> None:
        nonlocal is_standby
        if not is_standby:
            return
        publish_record(runtime, environ)
        _mark_allocation_lifetime(environ, "active")
        reserve_fleet_projects(environ)
        is_standby = False
        services.reload()
        station_process.ensure()
        log("fleet supervisor promoted")

    if resuming:
        log(
            f"job {environ.get('SLURM_JOB_ID') or '?'} restarted on "
            f"{_short_hostname()}; promoting instead of standing by"
        )
        promote()
    elif not is_standby:
        services.reload()
        station_process.ensure()

    stopping = threading.Event()
    threading.Thread(
        target=services.supervise_loop,
        args=(stopping,),
        name="fleet-services",
        daemon=True,
    ).start()
    # Opening read-write holds a write end open, so a read between requests
    # blocks for the next line instead of seeing end-of-file. The wait for that
    # line is bounded rather than blocking: the loop wakes on its own interval
    # so an exited child is collected without a request arriving, and reads
    # whichever whole lines the wakeup delivered.
    try:
        pending = b""
        recorded_stamp = code_stamp()
        serviced_stamp: str | None = None
        tested_at: float | None = None
        while True:
            _reap_finished_children()
            current_stamp = code_stamp()
            stamp_read = current_stamp != checkout_trust.IDENTITY_UNKNOWN
            interval_passed = (
                tested_at is None or clock() - tested_at >= MOVE_CHECK_INTERVAL_SECONDS
            )
            if recorded_stamp == checkout_trust.IDENTITY_UNKNOWN:
                # The identity this image would compare against did not answer
                # at start, so there is nothing to compare against yet: adopt
                # the checkout's stamp rather than testing on every tick, which
                # would loop forever while the read keeps failing.
                if stamp_read:
                    recorded_stamp = current_stamp
            elif stamp_read and current_stamp != recorded_stamp and interval_passed:
                # The cheap stamp has moved and the interval since the last
                # verdict has passed, so this pass pays for the verdict. It is
                # asked again after the next interval while the stamps still
                # differ: a refusal describes the tree at the moment it was
                # taken, and the tree can become loadable without its identity
                # moving -- dirt discarded, or an import probe that timed out.
                tested_at = clock()
                verdict = moved_checkout(recorded_stamp)
                action = moved_checkout_action(verdict, tree_dirty=tree_dirty())
                if action == "reexec":
                    # The checkout carries code this image does not, and it may
                    # be run: replace the image in place through the same path a
                    # manual ``reload`` takes, so the declared services it
                    # adopted keep running and a later reader sees one
                    # supervisor.
                    log(
                        f"code stamp moved from {recorded_stamp} to "
                        f"{current_stamp}; re-executing"
                    )
                    recorded_stamp = current_stamp
                    _reexec(exec_, standby=is_standby)
                elif action == "service-reload":
                    # The committed head carries code this image does not, and
                    # the working tree holds edits that are not that code. This
                    # image cannot be replaced in place without importing the
                    # edits, but the declared services owe the committed head's
                    # code: they are restarted from a published image of it,
                    # with their own copy of this supervisor still running.
                    if serviced_stamp != current_stamp:
                        serviced_stamp = current_stamp
                        log(
                            f"code stamp moved from {recorded_stamp} to "
                            f"{current_stamp}; the working tree holds "
                            "uncommitted edits, so the declared services are "
                            "restarted from the committed tree"
                        )
                    services.reload()
                elif action == "leave":
                    # The checkout carries code this image does not and may not
                    # be loaded, so neither this image nor a declared service it
                    # runs is replaced: the refusal is recorded with its reason,
                    # which is the whole of what a reader can act on.
                    log(
                        f"code stamp moved from {recorded_stamp} to "
                        f"{current_stamp}; the checkout is not trusted "
                        f"({verdict.detail}), so this image and the declared "
                        "services keep running the code they started on"
                    )
            if not is_standby and (other := superseding_job(environ)):
                stand_down(other)
            if not is_standby:
                station_process.ensure()
            if not readable_within(descriptor, REQUEST_WAIT_SECONDS):
                continue
            chunk = os.read(descriptor, REQUEST_READ_BYTES)
            if not chunk:
                continue
            pending += chunk
            while b"\n" in pending:
                raw, pending = pending.split(b"\n", 1)
                line = raw.decode("utf-8", "replace")
                if handle_line(
                    line,
                    runtime,
                    environ,
                    exec_,
                    services,
                    station_process=station_process,
                    standby=is_standby,
                    promote=promote,
                ):
                    continue
                return 0
    finally:
        # The reader's end is the stop path for everything it started: a stop
        # request, and an exception escaping the loop, both stop the declared
        # services here. A reload never reaches this, because exec replaces the
        # image without unwinding, so the services it adopted keep running.
        with suppress(OSError):
            os.close(descriptor)
        stopping.set()
        station_process.stop()
        services.stop_all()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Enter either the one-shot session start or the request loop."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    environ = os.environ
    if arguments == ["sample-node-disk"]:
        return sample_node_disk(environ)
    if arguments == ["reclaim-node-scratch"]:
        return reclaim_node_scratch(environ)
    if arguments == ["sample-session-scratch"]:
        return sample_session_scratch(environ)
    if arguments == ["check-interpreters"]:
        return sample_interpreter_permissions()
    if arguments == ["sample-test-processes"]:
        sample = sample_fleet_tests()
        print(
            f"{sample['tree_count']}\t{sample['rss_bytes']}\t"
            + json.dumps(sample["trees"])
        )
        return 0
    if arguments and arguments[0] == START_MODE:
        # A stop from the request loop ends the copy as an exit rather than a
        # kill, so the sizing client's detach in its finally block still runs.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
        strip_inherited_variables(environ)
        runtime = prepare_runtime(environ)
        name = arguments[1] if len(arguments) > 1 else ""
        layout = arguments[2] if len(arguments) > 2 else ""
        return start_session(name, layout, runtime, environ)
    if arguments and arguments[0] == SERVICE_MODE:
        name = arguments[1] if len(arguments) > 1 else ""
        return run_declared_service(name, arguments[2:], environ)
    return serve(environ, standby=arguments == ["--standby"])


if __name__ == "__main__":
    raise SystemExit(main())
