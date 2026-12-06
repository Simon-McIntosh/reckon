# ruff: noqa: I001, UP035
from __future__ import annotations
import dataclasses
import errno
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import (
    Path,
)
from contextvars import (
    ContextVar,
)
from typing import (
    Any,
    Callable,
    Mapping,
    MutableMapping,
)
from reckon import (
    _store,
    node_runtime,
)
from reckon.crew.node import (
    CrewError,
    WatcherRequired,
)
from reckon.crew.refusals import (
    format_refusal,
)
from reckon.crew.runs import (
    WATCH_LOG_ENV,
    WATCH_SEAT_LOST_EXIT,
    _process_start_time,
    _write_json,
    watch_lock_path,
    watch_log_path,
    watch_observer_alive,
    watch_state,
    watch_stream_path,
)
from reckon.crew.watch_unit import read_producer_start_failure


# Process startup and registration may receive only one scheduler slice in six
# while two CPU-bound jobs share a loaded host. Keep every watcher condition
# wait on this one six-times-unloaded bound so a red test reports a producer
# defect rather than which process won the scheduler.
WATCHER_LOAD_BOUND_SECONDS = 30.0


# Arming spawns a detached supervisor on purpose: a coordinator's producer has
# to outlive the process that armed it. Under a test the same act is a leak —
# the test ends, its configuration home is deleted, and the producer keeps
# polling a directory nothing will ever write to again. Measured before a
# manual reap: 25 live producers for one fixture project, the oldest 204 hours
# old, 14 of them polling an already-deleted temporary home. So arming refuses
# when the resolved configuration home lies under a pytest temporary
# directory, and the refusal is raised at the caller rather than skipped
# quietly. A pytest-named directory above the home is one signal; a pytest
# session's own declared --basetemp is the other, so a custom base temp whose
# directory carries no pytest name is still recognised. A test whose own
# subject is the producer lifecycle, and which reaps what it starts, says so
# through this variable.
WATCH_ARMING_ENV = "RECKON_WATCH_ARMING"
_PYTEST_TEMPORARY_ROOT = re.compile(r"^(pytest-of-.+|pytest-\d+)$")


# A watcher producer outlives the session that armed it and sweeps every
# session's runs, so it must run under no coordinator's identity. Inheriting
# one, it reads another session's environment as its own: a sweep composes a
# dispatch that resolves its coordinator from the inherited variables and hands
# a follower for some other session's run to whichever host the inherited
# process names. Measured on 2026-10-18: a watcher armed from a coordinator
# session drew five-day-old rows belonging to a session idle since 2026-10-07.
# One list names the variables, covering every one that
# ``dispatch_accounting._coordinator_runtime`` and ``_session_host_owner``
# consult -- a Claude Code session's process, id, messaging socket and token,
# and a Codex session's id and thread -- so a producer armed from either
# harness sheds its identity.
SESSION_IDENTITY_ENV_NAMES = (
    "CLAUDE_PID",
    "CLAUDECODE",
    "CODEX_SESSION_ID",
    "CODEX_THREAD_ID",
)
# Every ``CLAUDE_CODE_*`` variable names the session too, including the
# messaging socket and the token a session host is reached through, so the
# prefix is matched rather than each name enumerated.
SESSION_IDENTITY_ENV_PREFIX = "CLAUDE_CODE_"


def _is_session_identity_variable(name: str) -> bool:
    """Whether an environment variable names the coordinator session."""
    return name in SESSION_IDENTITY_ENV_NAMES or name.startswith(
        SESSION_IDENTITY_ENV_PREFIX
    )


def _without_session_identity(environment: Mapping[str, str]) -> dict[str, str]:
    """A copy of an environment with every coordinator session variable removed."""
    return {
        name: value
        for name, value in environment.items()
        if not _is_session_identity_variable(name)
    }


def _scrub_session_identity(environment: MutableMapping[str, str]) -> None:
    """Remove every coordinator session variable from a live environment.

    A producer's environment is fixed when it starts, but it reloads in place
    rather than restarting, so a producer armed before this scrub removes the
    identity here at its next reload and keeps its pid and its seat.
    """
    for name in [key for key in environment if _is_session_identity_variable(key)]:
        del environment[name]


def _watch_arming_intent() -> str:
    """Return the environment's stated arming intent: ``on``, ``off`` or ``""``."""
    return os.environ.get(WATCH_ARMING_ENV, "").strip().lower()


def watch_arming_suppressed() -> bool:
    """True when the environment forbids arming, so callers waive the watch.

    The suppression is expressed through the same waiver a `--no-watch`
    dispatch records, so a suppressed run is visible on its own record rather
    than being a producer that silently never existed.
    """
    return _watch_arming_intent() == "off"


def _running_under_pytest() -> bool:
    """True when this process is a pytest session or one of its workers."""
    return bool(
        os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("PYTEST_VERSION")
    )


def _current_and_ancestor_argvs(limit: int = 12) -> list[list[str]]:
    """The argv of this process and its ancestors, nearest first, bounded."""
    argvs: list[list[str]] = []
    pid = os.getpid()
    for _ in range(limit):
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            break
        argvs.append([os.fsdecode(item) for item in raw.split(b"\0") if item])
        rest = stat.rsplit(")", 1)[-1].split()
        parent = int(rest[1]) if len(rest) > 1 else 2
        if parent in (0, 1, pid):
            break
        pid = parent
    return argvs


def _declared_basetemp() -> Path | None:
    """The temporary root the enclosing pytest session was told to use.

    A session given a custom ``--basetemp`` names it on the command line, which
    this process carries itself in a serial run and inherits from the session
    master through its ancestors under ``pytest-xdist``. The default base temp
    is discovered instead by the ``pytest-of-*`` ancestor name, so only a
    declared one is read here, and only when a pytest session is running.
    """
    if not _running_under_pytest():
        return None
    for argv in _current_and_ancestor_argvs():
        for index, arg in enumerate(argv):
            if arg == "--basetemp" and index + 1 < len(argv):
                return Path(argv[index + 1])
            if arg.startswith("--basetemp="):
                return Path(arg.split("=", 1)[1])
    return None


def _temporary_home_root(home: Path) -> Path | None:
    """Return the throwaway test root containing ``home``, if there is one.

    Two signals name a throwaway home: a pytest-named directory above it, and
    the temporary root a running pytest session declared on its own command
    line. The second is what carries a custom ``--basetemp`` such as
    ``/tmp/anything``, whose directory carries no pytest name for the first to
    match, and it is read from the running session so an ordinary home outside
    that root is still armed.
    """
    for candidate in (home, *home.parents, *home.resolve().parents):
        if _PYTEST_TEMPORARY_ROOT.match(candidate.name):
            return candidate
    declared = _declared_basetemp()
    if declared is not None:
        root = declared.resolve()
        resolved = home.resolve()
        if resolved == root or root in resolved.parents:
            return declared
    return None


def _refuse_arming_under_a_throwaway_home(project: str) -> None:
    """Refuse to arm a producer that would outlive the home it reports into."""
    if _watch_arming_intent() == "on":
        return
    home = _store._config_home()
    root = _temporary_home_root(home)
    if root is None:
        return
    raise CrewError(
        format_refusal(
            "D18",
            f"refusing to arm the watch producer for {project}: the resolved "
            f"configuration home {home} lies under the throwaway test directory "
            f"{root}, so a detached producer would outlive the run that armed it "
            f"and poll a deleted home. Set {WATCH_ARMING_ENV}=on for a caller "
            "that reaps the producer it starts, or waive the watch instead.",
        )
    )


def _watch_executable() -> str:
    """Resolve the console entry point beside the running interpreter first."""
    adjacent = Path(sys.executable).with_name("reckon")
    if adjacent.is_file():
        return str(adjacent)
    executable = shutil.which("reckon")
    if executable:
        return executable
    raise CrewError(
        format_refusal("D19", "cannot start the project watcher: reckon is not on PATH")
    )


# The supervisor that starts one project's watcher as a background process and
# waits on it. It exports the watcher's log path into the environment the
# watcher inherits, taking the variable name and the path from its own argv.
#
# The path rides the argv rather than this process's environment because the
# fleet-delegated route does not spawn here: it hands this argv to the
# allocation's batch step, which starts it from the step's own environment, so
# a path only the arming process held would reach the watcher on the route that
# does not need it and be missing on the fleet route that does. Both routes are
# covered once the supervisor exports it, whichever process runs the argv.
_WATCH_PRODUCER_SUPERVISOR = (
    """
import os
import signal
import subprocess
import sys
import time

# The producer outlives the session that armed it, so it must carry none of
# that session's identity. The fleet route runs this supervisor from the batch
# step's own environment, so the scrub happens here rather than only at the
# Popen the process route makes. The names are the module's own list, rendered
# in because this script cannot import the arming process's modules.
for _name in __IDENTITY_NAMES__:
    os.environ.pop(_name, None)
for _name in [_key for _key in os.environ if _key.startswith(__IDENTITY_PREFIX__)]:
    os.environ.pop(_name, None)

os.environ[sys.argv[1]] = sys.argv[2]
first_delay = float(sys.argv[3])
cap = float(sys.argv[4])
steady_seconds = float(sys.argv[5])
project = sys.argv[6]
module_root = sys.argv[7]
delay = first_delay
crashes = 0
producer = None
stopping = None

def stop(signum, _frame):
    global stopping
    stopping = signum
    if producer is not None and producer.poll() is None:
        producer.send_signal(signum)

def seat_held_elsewhere(child_pid):
    # Asked of the module rather than reimplemented here: which producer owns a
    # project's seat, and whether that producer is still alive, is one answer
    # defined in one place. An unreadable answer reads as "no other producer",
    # which is the state that may be restarted.
    sys.path.insert(0, module_root)
    try:
        from reckon.crew.dispatch_watch import watch_seat_held_elsewhere
        return watch_seat_held_elsewhere(project, exclude_pid=child_pid)
    except Exception:
        return False

log_path = sys.argv[2]
message_limit = 500

def produced_message(offset):
    # The producer's own words, taken from what it appended to the log it was
    # handed. Its standard error goes to that same file rather than to the null
    # device, because a producer that exits at start has nothing else to say
    # and its reason is the only diagnosis a later reader can reach.
    try:
        with open(log_path, 'r', encoding='utf-8', errors='replace') as stream:
            stream.seek(offset)
            text = stream.read()
    except (OSError, ValueError):
        return ''
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ''
    return lines[-1][-message_limit:]

def note_failure(child_pid, status, message, giving_up):
    # Imported here for the same reason the seat answer is: this script runs
    # before the module it names is importable, and a failure inside the
    # recording must not hide the exit status the wrapper is about to raise.
    with open(log_path, 'a', encoding='utf-8') as log:
        log.write(f'reckon crew watch: producer for {project} exited at start '
                  f'with status {status}: {message}\\n')
    sys.path.insert(0, module_root)
    try:
        from reckon.crew.watch_unit import record_producer_start_failure
        record_producer_start_failure(project, pid=child_pid, status=status,
                                      message=message, attempts=crashes,
                                      giving_up=giving_up)
    except Exception:
        return

for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
    signal.signal(signum, stop)

while True:
    if stopping is not None:
        raise SystemExit(128 + stopping)
    try:
        offset = os.path.getsize(log_path)
    except OSError:
        offset = 0
    # The log directory is made here rather than left to the producer's own
    # adoption: a producer that never gets that far would otherwise fail on a
    # missing directory and lose the reason to a traceback nothing reads.
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, 'a', encoding='utf-8', errors='replace') as errlog:
        producer = subprocess.Popen(sys.argv[8:], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=errlog,
                                    close_fds=True)
        child_pid = producer.pid
        started = time.monotonic()
        if stopping is not None and producer.poll() is None:
            producer.send_signal(stopping)
        status = producer.wait()
        errlog.flush()
    ran_seconds = time.monotonic() - started
    producer = None
    if stopping is not None:
        raise SystemExit(128 + stopping)
    if status == __SEAT_LOST_EXIT__ and seat_held_elsewhere(child_pid):
        # Another live producer owns the project's seat. This one did not lose
        # the seat by failing to renew it, it was taken, and starting it again
        # would contest the seat the fleet already holds.
        raise SystemExit(status)
    if not (1 <= status <= 127 or status < 0):
        raise SystemExit(status)
    if ran_seconds >= steady_seconds:
        delay = first_delay
        crashes = 0
    else:
        crashes += 1
    message = produced_message(offset)
    if crashes == 5:
        with open(log_path, 'a', encoding='utf-8') as log:
            log.write('reckon crew watch stopped: producer crashed repeatedly; restart limit reached\\n')
        note_failure(child_pid, status, message, True)
        raise SystemExit(status)
    if crashes:
        note_failure(child_pid, status, message, False)
    time.sleep(delay)
    delay = min(delay * 2, cap)
""".replace("__IDENTITY_NAMES__", repr(SESSION_IDENTITY_ENV_NAMES))
    .replace("__IDENTITY_PREFIX__", repr(SESSION_IDENTITY_ENV_PREFIX))
    .replace("__SEAT_LOST_EXIT__", repr(WATCH_SEAT_LOST_EXIT))
)


def watch_seat_held_elsewhere(project: str, *, exclude_pid: int | None = None) -> bool:
    """Whether a producer other than ``exclude_pid`` holds the project's seat.

    A record naming another host's producer is taken at its word: that pid is
    not in this host's table, and the lease is the only evidence available. A
    record naming this host must name a process that is still running, because
    the record a producer leaves behind is the commonest thing here — the
    registration outlives the process that wrote it, and reading that as a
    live holder would decline every restart the seat actually needs.
    """
    from reckon.crew.host_lease import local_host

    state = watch_state(project)
    if not state["watcher_live"]:
        return False
    watcher = state["watcher"] or {}
    holder_pid = watcher.get("pid")
    if holder_pid is None:
        return False
    if exclude_pid is not None and str(holder_pid) == str(exclude_pid):
        return False
    holder_host = str(watcher.get("host") or "")
    if holder_host and holder_host != local_host():
        return True
    return _process_start_time(holder_pid) is not None


def _watch_producer_argv(project: str) -> list[str]:
    """Build the argv that starts one project's watcher as a background process."""
    from reckon.crew.fleet_supervisor import (
        BACKOFF_CAP_SECONDS,
        FIRST_BACKOFF_SECONDS,
        STEADY_RUN_SECONDS,
    )

    return [
        sys.executable,
        "-c",
        _WATCH_PRODUCER_SUPERVISOR,
        WATCH_LOG_ENV,
        str(watch_log_path(project)),
        str(FIRST_BACKOFF_SECONDS),
        str(BACKOFF_CAP_SECONDS),
        str(STEADY_RUN_SECONDS),
        project,
        str(Path(__file__).resolve().parents[2]),
        _watch_executable(),
        "crew",
        "watch",
        "--project",
        project,
    ]


@dataclasses.dataclass
class _SpawnedHandle:
    """The handle a fleet-delegated launch returns in place of a Popen.

    ``_ensure_watch_producer`` polls a producer handle to notice a producer
    that died before it took its seat. A spawn the batch step made cannot be
    polled from here — it is not this process's child — so the handle reports
    ``poll()`` as None and liveness is decided, as it always is, by the
    process-backed seat the producer registers when it starts.
    """

    pid: int

    def poll(self) -> None:
        return None


def _producer_start_failing(project: str) -> bool:
    """Whether the project's producer start is failing now.

    Read through the published state rather than the record alone, so the
    answer is the one a launch's own record carries: a producer that is live
    supersedes any older failure, and one that took the seat after a failure
    supersedes it too.
    """
    return bool(watch_state(project).get("producer_start_failure"))


def _start_watch_producer(project: str) -> Any:
    """Start a detached supervisor that remains the watcher's live parent.

    On the fleet node the detached child is reaped with the session step that
    made it, so the producer is spawned through the same FIFO a worker is, by
    the allocation's batch step.
    """
    _refuse_arming_under_a_throwaway_home(project)
    argv = _watch_producer_argv(project)
    fleet = _read_fleet_record()
    if (
        _fleet_spawn_enabled()
        and fleet is not None
        and _runs_inside_fleet_allocation(fleet)
    ):
        runtime_dir = _fleet_runtime_dir(fleet)
        if runtime_dir is not None:
            directory = watch_lock_path(project).parent
            directory.mkdir(parents=True, exist_ok=True)
            spec_path = directory / "producer.json"
            _write_json(spec_path, {"project": project, "argv": argv})
            pid = _spawn_through_fleet(
                runtime_dir,
                f"watch-{_watch_request_slug(project)}",
                spec_path,
                directory / FLEET_SPAWN_ACK_NAME,
            )
            return _SpawnedHandle(pid=pid)
    return subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # The producer must run in no coordinator's identity, so the arming
        # process's session variables are dropped rather than inherited.
        env=_without_session_identity(os.environ),
        start_new_session=True,
        close_fds=True,
    )


def _stop_watch_producer_within(project: str, timeout: float) -> None:
    """Bound seat release even when the producer does not honour SIGTERM.

    Unwatch waits for the seat lock after signalling. A separate process lets
    arming cancel that wait without leaving a thread holding the arm lock.
    The child inherits neither the arm descriptor nor any other held lock.
    """
    try:
        subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; sys.path.insert(0, sys.argv[1]); "
                    "from reckon.crew.recovery import unwatch; unwatch(sys.argv[2])"
                ),
                str(Path(__file__).resolve().parents[2]),
                project,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            close_fds=True,
            timeout=timeout,
            check=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise CrewError(
            f"watch producer for {project} did not release its seat within "
            f"{WATCHER_LOAD_BOUND_SECONDS:g}s; arming stopped"
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise CrewError(
            f"cannot release watch producer for {project}: {exc.stderr}"
        ) from exc


def _ensure_watch_producer(
    project: str, *, session: str | None = None
) -> dict[str, Any]:
    """Return the watcher state, starting at most one producer across calls.

    The returned state reports whether a producer is live rather than raising
    when one cannot be brought up: admission is the caller's decision, and the
    caller is also the only place that holds the session whose delivery is a
    separate question from the watcher's liveness.
    """
    _ensure_node_station()
    arming_lock = watch_stream_path(project).with_suffix(".arm.lock")
    arming_lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + WATCHER_LOAD_BOUND_SECONDS
    with arming_lock.open("a+b") as handle:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if _producer_start_failing(project):
                    # A producer whose start is failing is not waited on: the
                    # caller is not arming a working producer, so holding here
                    # would refuse every other launch for the bound while
                    # nothing was being brought up. The launch proceeds as one
                    # with no producer armed, and the failure record says so.
                    return watch_state(project, session=session)
                if time.monotonic() >= deadline:
                    raise CrewError(
                        f"watch arming lock {arming_lock} remained held for "
                        f"{WATCHER_LOAD_BOUND_SECONDS:g}s; arming stopped"
                    ) from None
                time.sleep(0.05)
        # Only producer identity belongs inside the launch mutex. Following
        # pipes or enumerating the fleet can wait on unrelated long-lived work.
        state = watch_state(project)
        if state["watcher_live"] and watch_observer_alive(state["watcher"]) is False:
            _stop_watch_producer_within(project, max(0.0, deadline - time.monotonic()))
            state = watch_state(project)
        if not state["watcher_live"]:
            attempt_started = time.time()
            supervisor = _start_watch_producer(project)
            while time.monotonic() < deadline:
                if watch_state(project)["watcher_live"]:
                    break
                if supervisor.poll() is not None:
                    break
                # The wrapper writes the start failure, and the spawn handle
                # cannot report it on the fleet-delegated route, so the record
                # ending the wait is what keeps a launch from sitting out the
                # whole bound on a start that has already failed.
                failure = read_producer_start_failure(project)
                if (
                    failure is not None
                    and float(failure["failed_at"]) >= attempt_started
                ):
                    break
                time.sleep(0.05)
    return watch_state(project, session=session)


def _ensure_node_station() -> None:
    """Ask the worker node's batch step for its station when none holds it."""
    from reckon.crew.fleet_supervisor import REQUEST_FIFO_NAME
    from reckon.crew.host_lease import HostLease, local_host

    if not _fleet_spawn_enabled():
        return
    fleet = _read_fleet_record()
    if fleet is None or not _runs_inside_fleet_allocation(fleet):
        return
    runtime = _fleet_runtime_dir(fleet)
    root, source = session_host_runtime_candidate()
    if runtime is None or root is None or source == "scratch":
        return
    lease = HostLease(
        root,
        "station",
        local_host(),
        os.getpid(),
        os.environ.get("SLURM_JOB_ID", ""),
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
    try:
        _write_fleet_request(
            runtime / REQUEST_FIFO_NAME,
            b"station\n",
            time.monotonic(),
        )
    except CrewError:
        # The batch step also ensures the station on its own pass. A missing
        # FIFO during startup must not hold a producer's arming path.
        return


# The session host a Claude Code session runs declares its request FIFO in a
# directory under the node-local runtime root, named for the Claude process and
# its kernel start tick so the pair survives /clear. Dispatch resolves the same
# path to ask that session's host for a follower before it refuses.
SESSION_HOST_DIRECTORY = "reckon-session-host"


def session_host_runtime_candidate(
    *,
    environ: Mapping[str, str] | None = None,
    run_user_root: str | Path | None = None,
) -> tuple[Path | None, str]:
    """The node-local root and which candidate produced it, or ``(None, "none")``.

    The same three candidates the host entry point chooses from, so a dispatch
    and the host it asks resolve the same directory: the session's own runtime
    directory first, then the per-user directory a login node provides, then the
    scratch root. The source it returns tells a caller which of the three it
    landed on, because only the first two are shared by every process on the
    node -- ``TMPDIR`` differs per session.

    ``environ`` and ``run_user_root`` are named so a caller can feed fixture
    values, exactly as ``reckon.host.host_facts`` does; the defaults are the
    process's own environment and the node's per-user runtime directory.
    """
    return node_runtime.runtime_root_candidate(
        environ=environ, run_user_root=run_user_root
    )


def session_host_runtime_root(
    *,
    environ: Mapping[str, str] | None = None,
    run_user_root: str | Path | None = None,
) -> Path | None:
    """The node-local root a session host's FIFO lives under, or None.

    Each candidate is node-local, so waiting on the FIFO costs nothing on
    shared storage. Public so the station's store resolves the same root the
    session host that starts it resolves; :func:`session_host_runtime_candidate`
    answers the same question beside the name of the candidate it chose.
    """
    return session_host_runtime_candidate(environ=environ, run_user_root=run_user_root)[
        0
    ]


def _session_host_runtime_root() -> Path | None:
    """The private spelling the crew dispatch surface re-exports."""
    return session_host_runtime_root()


def _session_host_owner() -> tuple[int, str] | None:
    """The calling Claude process as ``(pid, start tick)``, or None without one.

    The host belongs to this session's Claude process, not to the crew session
    name, so every path that names it -- the request FIFO and the census record
    -- is built from this pair, which stays fixed across ``/clear``. A caller
    not running under Claude Code, or one whose Claude process the kernel no
    longer reports, has no host to name.
    """
    harness, _session, _transcript = _coordinator_runtime()
    if harness != "claude-code":
        return None
    try:
        pid = int(str(os.environ.get("CLAUDE_PID") or ""))
    except ValueError:
        return None
    if pid <= 1:
        return None
    start = _process_start_time(pid)
    if not start:
        return None
    return pid, start


def _calling_session() -> str:
    """The crew session this process runs under, or "" outside a harness.

    A session host belongs to the harness process that launched it, so the
    session a host serves is the one its process reports here. A caller that has
    to decide whether a host it can reach is the right one reads this rather
    than the session name it is acting on: a run's session names the pair, not
    the process asking.
    """
    harness, session, _transcript = _coordinator_runtime()
    return str(session or "") if harness else ""


def _session_host_fifo_path(owner: tuple[int, str]) -> Path | None:
    """Name the request FIFO a session host owns from its ``(pid, start)`` pair.

    Both this module and the host entry point resolve one FIFO for a session's
    Claude process, so the composition lives here once -- the host imports it
    deferred, exactly as it imports the directory name and runtime-root order
    from here -- rather than two spellings that agree only until one changes.
    A missing runtime root yields no path, the same way an unresolvable owner
    does for each caller.
    """
    root = _session_host_runtime_root()
    if root is None:
        return None
    pid, start = owner
    return root / SESSION_HOST_DIRECTORY / f"{pid}-{start}.fifo"


def _session_host_fifo() -> Path | None:
    """Resolve the calling Claude session's host FIFO, or None when there is none."""
    owner = _session_host_owner()
    if owner is None:
        return None
    return _session_host_fifo_path(owner)


def _session_host_waiting() -> bool:
    """Whether the calling session's host is waiting on its FIFO to be asked.

    A dry run must report the delivery a real dispatch would reach without
    writing to the FIFO, because a dry run starts nothing and a write starts a
    follower. A host publishes that it is waiting by holding its FIFO's
    descriptor open across the wait, so the liveness read here is the same
    non-blocking open the real request uses, closed without a byte: an open
    succeeds only while a reader holds the other end, and a FIFO with no reader
    is a host that has gone. A real dispatch writes that reader and the host
    attaches; with no reader it falls through to the Monitor path, and the
    prediction does too. A host that is wedged while still holding its FIFO
    open reads the same as a live one here; a dry run cannot tell a wedged host
    from a live one without writing a request, which is the one thing it must
    not do.
    """
    fifo = _session_host_fifo()
    if fifo is None:
        return False
    try:
        # A deadline already in the past asks for a single attempt: a reader
        # not yet on the FIFO is a fallback, not a wait.
        descriptor = _open_request_fifo(fifo, time.monotonic())
    except CrewError:
        return False
    os.close(descriptor)
    return True


# The host writes its census of running children to a directory the host module
# owns, one record per session, named for the Claude process and its kernel
# start tick. Dispatch reads that record to tell a follower the host runs from
# one a coordinator armed by hand.
def _session_host_record_path() -> Path | None:
    """The calling Claude session's host census record, or None without a host.

    Both the directory and the filename suffix are the host module's own, so the
    name dispatch reads is the name the host wrote rather than a second spelling
    of it, and an override that moves the host's records moves this reader with
    them.
    """
    owner = _session_host_owner()
    if owner is None:
        return None
    from reckon.crew.session_host import RECORD_SUFFIX, _state_dir

    pid, start = owner
    return _state_dir() / f"{pid}-{start}{RECORD_SUFFIX}"


def _session_host_child_pid(project: str, session: str) -> int | None:
    """The live child this session's own host runs for a pair, or None.

    The census is the only record of what the calling session's host started: a
    settled child is named with a null pid, so a pid here is a follower running
    now. A follower another host registered, or one a coordinator armed by hand,
    appears in the session's attachment and in no census of this host's, so a
    caller deciding whether *its own* session is followed reads this and not the
    session-wide attachment.
    """
    path = _session_host_record_path()
    if path is None:
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, Mapping):
        return None
    for child in payload.get("children") or ():
        if not isinstance(child, Mapping):
            continue
        if str(child.get("project")) != project:
            continue
        if str(child.get("session")) != session:
            continue
        pid = child.get("pid")
        if isinstance(pid, int) and pid > 0:
            return pid
    return None


def _session_host_runs_follower(
    project: str, session: str, follower_pid: int | None
) -> bool:
    """Whether the calling session's host runs the follower attached for a pair.

    A session may already be attached when a dispatch arrives -- an earlier
    dispatch asked its host, or the plugin's monitor attached a follower at
    session start. Asking the host again would change nothing, and reporting
    ``monitor`` would hand the caller an arming line for a follower the host
    already consumes. The host's own census names every child it started, so a
    child for this project and session carrying the pid the live registration
    holds is the fact that the follower is the host's rather than one a
    coordinator armed by hand.
    """
    if follower_pid is None:
        return False
    return _session_host_child_pid(project, session) == follower_pid


def _ask_session_host(
    project: str, session: str | None, answer: Callable[[], bool]
) -> bool:
    """Write one follow request and wait, bounded, for ``answer`` to hold.

    The request line is composed once, in ``_request_host_follower``, rather
    than spelled at each caller, so a caller that needs only the write -- the
    follower handing over -- shares the one place the line is written. A caller
    that must see the host act on it hands in its own reading of the answer:
    dispatch asks whether this host now runs a child for the pair, and the
    re-arm asks the same of its own host. Without a host, or when the
    answer does not hold within the producer bound, this reports False and the
    caller falls back exactly as it does with no host at all.
    """
    if not session or not _request_host_follower(project, session):
        return False
    deadline = time.monotonic() + WATCHER_LOAD_BOUND_SECONDS
    while time.monotonic() < deadline:
        if answer():
            return True
        time.sleep(0.1)
    return False


def _await_session_host_child(project: str, session: str) -> bool:
    """Whether this host runs a live child for the pair, within the ask's bound.

    The wait is the one a request waits out, bounded by the same producer
    deadline, so a caller that has already delivered its request reads the same
    answer the ask would: the host's own live child for the pair, or nothing.
    """
    deadline = time.monotonic() + WATCHER_LOAD_BOUND_SECONDS
    while time.monotonic() < deadline:
        if _session_host_child_pid(project, session) is not None:
            return True
        time.sleep(0.1)
    return False


def _ask_session_host_for_follower(project: str, session: str | None) -> bool:
    """Ask this session's host to follow the project, returning whether it did.

    The answer is this host's own live child for the pair, which is what makes
    the finished run reach the session: a session attached through another
    host's follower, or through one a coordinator armed by hand, shows nothing
    of an ask this host did not serve. Without a host, or when it does not
    attach within the caller's bound, this reports False and the caller admits
    exactly as it does today.

    The host publishes the child's pid the instant it spawns it, while the
    follower registers itself only once its interpreter has started, so the
    census alone answers before the session can hear anything. Reading only the
    census therefore refuses a session's first dispatch for want of a
    registration the host it just asked is about to create. The answer is the
    session's live registration: that is the fact the delivery guard reads, so
    the ask and the guard cannot disagree about whether the run reaches the
    pane.
    """
    from reckon.crew.runs import follower_state

    return _ask_session_host(
        project,
        session,
        lambda: bool(follower_state(project, session).get("live")),
    )


def _rearm_session_follower(project: str, session: str | None) -> tuple[bool, str]:
    """Re-arm a settled follower for the run's pair, answering why when it did not.

    A resume launches a worker the session's pane has to show, and a resume
    sends no dispatch request, so a pair whose host child has settled stays idle
    until some later dispatch happens to ask again. The pair's session owns its
    follower, so the request goes to the host that runs that session: a resume
    issued from another session hands the run to the run's own live host, and
    falls back to the calling session's waiting host, unmarked, only when the
    run's session has no live host -- a session with nothing of its own running
    is shown by the pane that restarted the work.

    The answer, when the re-arm is the session's own, is this host's live child
    for the pair -- a session attached through another host's follower, or
    through one a coordinator armed by hand, shows nothing of a re-arm this host
    did not make.
    """
    if not session:
        return False, "the run records no session, so no host owns its follower"
    calling = _calling_session()
    if calling != session:
        # The run goes to its own session's live host, and to this process's
        # waiting host -- the pane the caller watches, unmarked -- only when
        # that session has none. Report the refusal only when no waiting host
        # took it.
        handoff = hand_off_mismatched_session(project, session)
        # A resume composes no launch record, so the hand-off it recorded is
        # dropped here rather than left for a later dispatch to claim.
        take_session_hand_off()
        # A delivered request is not a follower: the answer is this host's live
        # child for the pair, observed within the same bound the matched ask
        # waits out, so a resume never reports a re-arm the pane does not show.
        if handoff is not None and handoff.get("handed_to") == "owning-session":
            return True, ""
        if (
            handoff is not None
            and handoff["handed_to_host"]
            and _await_session_host_child(project, session)
        ):
            return True, ""
        return False, (
            f"the run belongs to session {session}, and no waiting host for the "
            f"calling session {calling or '(none)'} took it"
        )
    rearmed = _ask_session_host(
        project, session, lambda: _session_host_child_pid(project, session) is not None
    )
    if rearmed:
        return True, ""
    return False, f"session {session}'s host runs no follower for the pair"


def _request_host_follower(project: str, session: str | None) -> bool:
    """Write one follow request to this session's host FIFO, returning success.

    The request is one JSON line naming the project and the session, written to
    the host's FIFO through the same non-blocking write the fleet spawn uses, so
    a FIFO with no reader means no host and falls back at once rather than
    stalling. The FIFO belongs to the calling process's host, so a pair named
    for any other session would be followed by a host that does not own it: the
    request is written only when the pair is this process's own session, and
    its ``owner_checked`` mark records that the guard passed for the host that
    reads the line. This is the write alone; a caller that must see the host
    attach composes it with its own wait, and a caller that is itself the
    follower handing over only needs the request delivered before it exits.
    """
    if not session:
        return False
    if session != _calling_session():
        return False
    fifo = _session_host_fifo()
    if fifo is None:
        return False
    return _deliver_request(fifo, project, session)


def _request_line(project: str, session: str, *, owner_checked: bool = True) -> bytes:
    """The one request line written to a session host's FIFO.

    ``owner_checked`` says the pair is the reading host's owner's own session.
    A host keeps a marked pair across its restarts, so the mark is written only
    for a pair the reading host owns.
    """
    return (
        json.dumps(
            {"project": project, "session": session, "owner_checked": owner_checked}
        ).encode("utf-8")
        + b"\n"
    )


def _deliver_request(
    fifo: Path, project: str, session: str, *, owner_checked: bool = True
) -> bool:
    """Write one follow request to ``fifo``, without waiting for a reader.

    The deadline is already in the past, which asks ``_write_fleet_request``
    for a single attempt: a FIFO with no reader is a fallback, not a wait.
    """
    try:
        _write_fleet_request(
            fifo,
            _request_line(project, session, owner_checked=owner_checked),
            time.monotonic(),
        )
    except CrewError:
        return False
    return True


_SESSION_HAND_OFF: ContextVar[dict[str, Any] | None] = ContextVar(
    "crew_session_hand_off", default=None
)


def take_session_hand_off() -> dict[str, Any] | None:
    """The hand-off this dispatch recorded, cleared as it is read.

    A dispatch arranges its follower before it composes the launch record, so
    the hand-off is carried between the two steps in this process. Reading it
    clears the slot, which is what keeps it a per-dispatch fact: a later
    dispatch in the same process cannot inherit one, and a record that reads
    ``None`` names a dispatch whose session matched its caller.
    """
    handoff = _SESSION_HAND_OFF.get()
    _SESSION_HAND_OFF.set(None)
    return handoff


def _mismatch_stream() -> Any:
    """Where the hand-off line is written, or None when nothing reads it.

    A dispatch's stdout carries its payload, and a reader parsing that payload
    cannot have a line beside it. The line is for the operator, so it is
    written where a terminal receives it and nowhere else: a piped dispatch
    carries the same fact in its ``host_handoff`` field, which a caller reads
    instead of the line.
    """
    return sys.stdout if sys.stdout.isatty() else None


def _emit_session_mismatch(line: str) -> None:
    """Write the hand-off line to the terminal that asked for the dispatch."""
    stream = _mismatch_stream()
    if stream is not None:
        print(line, file=stream, flush=True)


def _owning_session_host_fifo(session: str) -> Path | None:
    """The request FIFO of the live host whose owner runs ``session``, or None.

    The host census names each host by its owner process, and the harness's
    own session records name the session each process runs, so the pair of
    readings finds the host a session's runs belong to. A session whose
    process has no live host has none.
    """
    from reckon.crew import harness_sessions, session_host

    directory = harness_sessions.sessions_dir()
    for record in session_host.live_census():
        owner = record.get("owner")
        if not isinstance(owner, Mapping):
            continue
        pid = owner.get("pid")
        start = owner.get("start_time")
        if not isinstance(pid, int) or not start:
            continue
        try:
            entry = json.loads((directory / f"{pid}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(entry, Mapping) and str(entry.get("sessionId") or "") == session:
            return _session_host_fifo_path((pid, str(start)))
    return None


def _session_mismatch_line(handoff: Mapping[str, Any]) -> str:
    """The one line a mismatched dispatch prints, naming both sessions."""
    requested = handoff["requested_session"]
    calling = handoff["calling_session"] or "no calling session"
    if handoff["handed_to_host"] and handoff.get("handed_to") == "owning-session":
        return (
            f"dispatch session {requested} differs from calling session {calling}; "
            f"session {requested}'s own host took the run"
        )
    if handoff["handed_to_host"]:
        return (
            f"dispatch session {requested} differs from calling session {calling}; "
            f"session {requested} has no live host, so the calling session's "
            "waiting host took the run"
        )
    return (
        f"dispatch session {requested} differs from calling session {calling}; "
        "no waiting host received the run"
    )


def hand_off_mismatched_session(
    project: str, session: str | None
) -> dict[str, Any] | None:
    """Hand a mismatched dispatch's run to the calling session's waiting host.

    The host that runs a session's follower is named for the Claude process
    issuing the request, so a request naming another session reaches this
    process's host. ``_request_host_follower`` refuses such a pair because that
    host does not own the session; a refusal on its own leaves the caller's
    pane with no run and no reason. This path writes the request deliberately:
    the caller's pane is the one that has to show the run, the pair stays the
    run's own because that is the pair the run is registered under, and one
    line on stdout names both sessions so the hand-off is never silent.

    ``None`` is returned when the two names agree, leaving the ordinary ask
    path untouched. Otherwise one line naming both sessions is printed, the
    hand-off is left for ``take_session_hand_off`` to put on the launch record
    the dispatch composes next, and the ``host_handoff`` record names the
    requested session, the calling session, and whether a waiting host took the
    request.
    """
    calling = _calling_session()
    requested = str(session or "")
    if not requested or requested == calling:
        return None
    # A host follows its own session's runs and nothing else: a pair handed to
    # the caller's host made every later run of the other session arrive in the
    # caller's pane, and the ownership mark kept it there across restarts. The
    # run goes to its own session's host; only a session with no live host is
    # shown by the caller's, and that pair is never marked the caller's own.
    handed = False
    handed_to = ""
    owner_fifo = _owning_session_host_fifo(requested)
    if owner_fifo is not None:
        handed = _deliver_request(owner_fifo, project, requested)
        handed_to = "owning-session" if handed else ""
    if not handed:
        fifo = _session_host_fifo()
        if fifo is not None and _session_host_waiting():
            handed = _deliver_request(fifo, project, requested, owner_checked=False)
            handed_to = "calling-session" if handed else ""
    handoff: dict[str, Any] = {
        "requested_session": requested,
        "calling_session": calling,
        "handed_to_host": handed,
        "handed_to": handed_to,
    }
    _emit_session_mismatch(_session_mismatch_line(handoff))
    _SESSION_HAND_OFF.set(handoff)
    return handoff


def _session_host_may_be_waiting() -> bool:
    """Whether a host for this Claude process might be waiting, cheaply.

    The follower asks this on its start-up path, before it has delivered
    anything, and resolving the owner behind ``_session_host_waiting`` costs a
    transcript lookup that would delay the first delivered row for every
    follower even when there is no host at all. A host names its FIFO for this
    Claude process, so a directory scan for a FIFO under this pid is enough to
    know there is nothing to ask without resolving the owner; only when one is
    present does the full, owner-resolving check run. This is a gate, not the
    answer: a FIFO here may still hold no reader, which ``_session_host_waiting``
    settles.
    """
    root = _session_host_runtime_root()
    if root is None:
        return False
    pid = str(os.environ.get("CLAUDE_PID") or "").strip()
    if not pid:
        return False
    try:
        names = os.listdir(root / SESSION_HOST_DIRECTORY)
    except OSError:
        return False
    prefix = f"{pid}-"
    return any(name.startswith(prefix) and name.endswith(".fifo") for name in names)


def _hand_off_to_waiting_host(project: str, session: str | None) -> bool:
    """Hand a hand-armed follower's session to a waiting host, if one is waiting.

    A session whose host is waiting owns its own delivery, so a follower armed
    by hand beside it only duplicates the pane and ends at its lifetime. Writing
    the pair to the host lets the host run its own long-lived follower once the
    hand-armed one is gone. Only a host already waiting on its FIFO is asked: a
    session with no host, or a host that has gone, keeps the Monitor path
    unchanged, so this never turns a working arming into a silent one. The
    request is written through ``_request_host_follower``, the same single
    spelling of the request line the waiting ask uses.
    """
    if not _session_host_waiting():
        return False
    return _request_host_follower(project, session)


def _released_follower_warning(dispatch_watch: Mapping[str, Any]) -> str:
    """Name the released registration and the command that re-arms it.

    The text carries the paste-ready attach command verbatim, because a warning
    that only says delivery stopped leaves the operator to reconstruct the one
    command that restores it.
    """
    attach = str(dispatch_watch.get("attach_line") or "").strip()
    return (
        "this session armed a follower whose registration was released, so this "
        "run's completion will not wake it; re-arm delivery with "
        f"`{attach}`"
    )


def _unmet_follower_conditions(
    project: str,
    dispatch_watch: Mapping[str, Any],
    *,
    session: str | None,
) -> list[str]:
    """Name every reason this session's delivery is not in place, at once.

    The conditions stand alone — no producer, no registration, a follower
    whose lines reach nothing — and a caller can only fix the one a refusal
    names, so a refusal naming one at a time costs a round trip per condition.
    Measured on one worker: three refusals, about twenty-five minutes. The
    list is reported whole, and one command clears every session-side entry on
    it.
    """
    from reckon.crew.runs import follower_state, list_followers

    conditions: list[str] = []
    if not dispatch_watch.get("watcher_live"):
        ensure = str(dispatch_watch.get("ensure_line") or "").strip()
        line = f"no live crew watcher process is reading project {project!r}"
        if ensure:
            line += (
                f"; one is started with `{ensure}`, which is safe to run "
                "against a watcher that is already up"
            )
        conditions.append(line)
    if not session:
        conditions.append(
            "no session was named, so no follower's pane is this run's destination"
        )
        return conditions
    if dispatch_watch.get("session_attached") or dispatch_watch.get(
        "session_follower_released"
    ):
        # An attached session hears the run, and a released one is admitted
        # with the re-arm warning rather than a refusal.
        return conditions
    state = follower_state(project, session)
    # A peer's follower is project-global and feeds the peer, never this
    # session, so naming the sessions that do deliver answers the question the
    # caller is left with when its own delivery is not in place.
    others = sorted(
        str(row.get("session") or "")
        for row in list_followers(project)
        if row.get("live") and str(row.get("session") or "") != session
    )
    peers = (
        "; sessions delivering for this project right now: "
        + ", ".join(repr(name) for name in others)
        if others
        else ""
    )
    if state.get("registered"):
        conditions.append(
            f"session {session!r} has a follower that is not delivering: "
            f"{state.get('not_live_because')}{peers}"
        )
    else:
        conditions.append(f"session {session!r} has no registered follower{peers}")
    return conditions


class _FollowerAdmissionUnmet(WatcherRequired):
    """A dispatch refused for every unmet follower condition in one result.

    The conditions are independent and fixing one reveals the next, so a
    refusal that names a single condition teaches the caller one at a time.
    This refusal names the whole list and the one follower command that clears
    it, and it keeps the error key and exit code :class:`WatcherRequired`
    already answers with so a caller reading the documented channel sees the
    same verdict either way.
    """

    def __init__(
        self,
        project: str,
        watch: Mapping[str, Any],
        *,
        session: str | None,
        conditions: list[str],
    ) -> None:
        self.project = project
        self.watch = dict(watch)
        self.session = session
        self.conditions = list(conditions)
        attach = str(watch.get("attach_line") or "reckon crew follow").strip()
        unmet = "\n".join(f"- {condition}" for condition in self.conditions)
        count = len(self.conditions)
        plural = "condition" if count == 1 else "conditions"
        CrewError.__init__(
            self,
            format_refusal(
                "D13",
                f"session {session!r} would not hear this run finish; "
                f"{count} follower {plural} unmet, named together so one "
                f"dispatch reaches the fix:\n{unmet}\n"
                f"Arm `{attach}` with the harness primitive that reports each "
                "line as it is written -- named for this host in reckon-build "
                "references/orchestrator-harness/<harness>.md -- then dispatch "
                "again. A copied-but-wrongly-armed line is the common case: the "
                "command is right and its lines still end where nothing reads "
                "them. Or pass --no-watch to waive delivery for a synchronous "
                "dispatch",
            ),
        )


def _producer_start_failure_warning(project: str, failure: Mapping[str, Any]) -> str:
    """Say that the launch proceeds with no producer armed, and why.

    A producer start that fails is not a reason to refuse the work: the run is
    still launched, and what the session loses is the sweep that would notice
    its end. The warning names that loss and the producer's own words, because
    the fix is the producer's and the reason is the only thing that names it.
    """
    message = str(failure.get("message") or "").strip()
    log = str(failure.get("log_path") or watch_log_path(project))
    return (
        f"no watch producer is armed for {project!r}: its start failed "
        f"(exit status {failure.get('exit_status')}) with {message or 'no message'}, "
        f"recorded in {log}. This launch was admitted with no producer armed, "
        "so nothing sweeps the run's end until a producer starts; re-arm it "
        f"with `reckon crew watch --ensure --project {project}`."
    )


def _watcher_delivery_admission(
    project: str,
    dispatch_watch: Mapping[str, Any],
    *,
    session: str,
    launch_kind: str,
    delivery: str = "monitor",
) -> str | None:
    """Decide whether a session's delivery admits the dispatch.

    Three cases, and the whole point is that they are told apart. An attached
    session needs nothing. A session whose registration was released — it armed
    a follower that has since expired — is admitted while the watcher process
    is live, and handed the re-arm warning: the project is still watched, and
    the run's own record keeps the delivery it was missing visible to a later
    reader. Everything else is refused, and every unmet condition is named in
    the one refusal rather than one per round trip. A project whose producer
    start has failed is the fourth: the launch is admitted with no producer
    armed, and the warning names the failure rather than refusing the work.

    ``delivery`` names how the session's follower was sought — ``"host"`` when a
    session host attached it, ``"monitor"`` otherwise. It rides the refusal too,
    so a caller that fell back to the Monitor path is told so rather than left
    to infer it.

    Returns the warning line when a released session proceeds, and ``None``
    when the session is attached or the launch kind carries no delivery.
    Raises :class:`WatcherRequired` for a session that would not hear the run,
    whatever the launch kind, and for any launch kind with no live producer.
    """
    from reckon.crew.dispatch_batch import ADMISSION_SERVICE_SESSION

    if launch_kind != "cli" or session == ADMISSION_SERVICE_SESSION:
        # A request the admission service filed for a plan no live session
        # coordinates belongs to no session that could ever arm a follower, so
        # requiring one refuses it on every pass. Its run is heard the way an
        # unattended run is: the station's sweep reviews what it delivers and
        # the lander lands it, both reading the project's producer, which is
        # the one condition still required here.
        # A launch that is not a session delivery — an in-harness node preparing
        # a directive — has no follower of its own to judge, so the conditions
        # below do not apply to it. The producer does apply: every launch kind
        # reads the project's watch seat, so its absence is refused here for
        # this kind too, as the call site refused it for all kinds.
        failure = dispatch_watch.get("producer_start_failure")
        if failure:
            return _producer_start_failure_warning(project, failure)
        if dispatch_watch.get("watcher_live"):
            return None
        refusal = WatcherRequired(project, dispatch_watch)
        refusal.delivery = delivery
        raise refusal
    failure = dispatch_watch.get("producer_start_failure")
    if failure:
        # A launch is not refused because a producer cannot start: it proceeds
        # as it would with no producer armed, and the warning is what says so
        # in the launch's own record and in the caller's answer.
        return _producer_start_failure_warning(project, failure)
    if dispatch_watch.get("session_follower_released") and dispatch_watch.get(
        "watcher_live"
    ):
        return _released_follower_warning(dispatch_watch)
    conditions = _unmet_follower_conditions(project, dispatch_watch, session=session)
    if conditions:
        refusal = _FollowerAdmissionUnmet(
            project, dispatch_watch, session=session, conditions=conditions
        )
        refusal.delivery = delivery
        raise refusal
    return None


def _open_request_fifo(fifo: Path, deadline: float) -> int:
    """Open a request FIFO for writing, retrying while no reader holds it.

    Opening a FIFO for writing blocks until a reader holds the other end, so
    the open is non-blocking: a FIFO not yet created, or a reader not yet
    there, is retried until the deadline rather than hung on, and neither
    arriving within it is a refusal. The
    caller owns the returned descriptor and closes it. This is the one spelling
    of the reconnect-or-fall-back open, shared by the batch step's request
    write and by the dry run's read of the session host's liveness. A deadline
    already in the past asks for a single attempt.
    """
    while True:
        try:
            return os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as exc:
            if exc.errno in {errno.ENOENT, errno.ENXIO} and time.monotonic() < deadline:
                time.sleep(FLEET_REQUEST_POLL_SECONDS)
                continue
            raise CrewError(
                f"the fleet's request FIFO {fifo} could not be written: {exc}"
            ) from exc


from .dispatch_accounting import (  # noqa: E402
    _coordinator_runtime,
)

from .dispatch_launch import (  # noqa: E402
    FLEET_REQUEST_POLL_SECONDS,
    FLEET_SPAWN_ACK_NAME,
    _fleet_runtime_dir,
    _fleet_spawn_enabled,
    _read_fleet_record,
    _runs_inside_fleet_allocation,
    _spawn_through_fleet,
    _watch_request_slug,
    _write_fleet_request,
)
