"""One node-local writer for fleet observations and their transition stream."""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import signal
import sys
import threading
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reckon import _store, checkout_trust, file_memo, flight, run_store
from reckon._timestamps import parse_utc
from reckon.crew import (
    census,
    dispatch_claims,
    follower_registration,
    follower_reload,
    obligation_snapshot,
    promotion_requests,
    recovery,
    recovery_liveness,
    recovery_watch,
    resumption,
    runs,
    station_obligations,
    station_store,
    station_subscriber,
    ticker,
)
from reckon.crew.host_lease import LEASE_RENEW_SECONDS, HostLease, local_host
from reckon.crew.open_run_index import operational_read
from reckon.crew.run_paths import crew_home
from reckon.crew_follow_commands import (
    _FOLLOWER_IMAGE_COMMIT_ENV as IMAGE_IDENTITY_ENV,
)
from reckon.crew_follow_commands import _FOLLOWER_IMAGE_PIN_ENV as IMAGE_PIN_ENV
from reckon.crew_follow_commands import _FOLLOWER_SOURCE_ROOT_ENV as SOURCE_ROOT_ENV

# The bound a per-project refresh must finish inside. The per-project refresh
# walks the whole fleet to predict and judge what it owes, and its cost scales
# with the fleet's population, so a bound is the only reading that says whether
# it is keeping up. A stage that passes it reports the project and read it is in
# rather than going quiet, so a refresh over this bound names the work that
# overran it rather than presenting as a station that stopped.
REFRESH_STAGE_BOUND_SECONDS = 60.0

# How often one session's sweep runs with no fleet change to trigger it. A
# provider hold and a declared external wait both end on the clock, so a
# station that swept only on change would leave a lapsed run until something
# else in the fleet moved.
SWEEP_BEAT_SECONDS = resumption.DEFAULT_SWEEP_SECONDS

# How many sessions' sweeps run at once. Every sweep runs on the station's one
# interpreter, so its CPU work is serialised by the interpreter lock whatever
# the thread count, and each extra thread only takes a further share from the
# tick that wakes sessions: with one thread per session, about eighteen sweeps
# left the tick a few percent of the interpreter and a pass of over ten
# minutes. Four keep a sweep's storage waits overlapped with another's work.
SWEEP_CONCURRENCY = 4

# The sweep's own record of who ran it. The station is not a follower and has
# no session of its own, so it takes the shared slot a hand-run pass uses
# rather than a follower's per-session entry.
SWEEP_WRITER = {"kind": "other", "key": "station"}

# How often the station clears follower registrations whose session has ended.
# A released registration is dead as soon as its follower exits, so an hourly
# pass bounds a registry that otherwise grows by one file per session that ever
# followed a project. The pass opens every registration in every project to take
# its lock, which is too much for the five-second beat, so the station records
# when it last ran rather than reusing a single session's change signal: no
# session's departures are what make a registry grow.
FOLLOWER_PRUNE_BEAT_SECONDS = 60 * 60

# How old a released registration must be before the station removes it. The
# lock, not the age, is what keeps a delivering follower: a follower armed in
# the morning and still delivering at night survives whatever its file says. The
# day keeps a session that released and re-armed moments later, as at a
# re-exec, from being removed between the two.
FOLLOWER_REGISTRATION_RETENTION_SECONDS = 24 * 60 * 60


class StationHeldError(RuntimeError):
    """A station already holds this node's writer lease."""


# How often the station's own liveness beat is written. It is a handful of
# seconds because the beat's whole job is to stay inside the stale window while
# a tick is busy: the tick can spend minutes in one per-project refresh, and a
# beat written only by the tick hands every reader a station that reads stopped
# while it is working.
STATION_BEAT_SECONDS = 5.0


def _start_thread(run: Callable[[], None]) -> None:
    threading.Thread(target=run, name="station-sweep", daemon=True).start()


class StationBeat:
    """Write the station's heartbeat from a thread of its own.

    The beat is the one fact an off-node reader has about this station being
    alive, and the tick is the worst place to write it: a tick walks mounted
    projects across ledger reads and path resolution, and under a loaded
    filesystem one takes minutes. So liveness is written here, on its own
    thread and a node-local file, for as long as the process lives; what the
    tick records instead is progress -- the stage it has entered and the
    instants that bound it -- and the reader compares the two to tell a slow
    station from a stopped one.
    """

    def __init__(
        self,
        root: Path,
        *,
        beat_seconds: float | None = None,
        clock: Callable[[], datetime] | None = None,
        guard: station_store.StoreWriteGuard | None = None,
    ) -> None:
        self.root = root
        self.beat_seconds = (
            STATION_BEAT_SECONDS if beat_seconds is None else beat_seconds
        )
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self.guard = guard
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._publisher: threading.Thread | None = None
        self._publication_due = threading.Event()
        self._publication_lock = threading.Lock()
        self._pending: tuple[dict[str, str], str | None] | None = None

    def _local_beat(self) -> tuple[dict[str, str], str | None]:
        """Write liveness without taking the tick's database writer lock."""
        from reckon._store import write_json_atomically

        def read(connection):
            markers = obligation_snapshot._station_markers(connection)
            row = connection.execute(
                "SELECT value FROM station WHERE key = ?",
                (station_store.CREW_HOME_KEY,),
            ).fetchone()
            return markers, None if row is None else str(row[0])

        answered, reading = obligation_snapshot._station_read(
            self.root / station_store.DATABASE_NAME, read
        )
        if not answered:
            raise RuntimeError("the station's heartbeat could not read its identity")
        markers, home = reading
        markers[station_store.HEARTBEAT_KEY] = self._clock().isoformat()
        if self.guard is not None:
            self.guard.check()
        write_json_atomically(
            self.root / obligation_snapshot.STATION_HEARTBEAT_NAME,
            {key: markers[key] for key in ("heartbeat", "store_identity")},
            fsync=False,
        )
        return markers, home

    def beat_once(self) -> None:
        """Move the local beat and synchronously publish one off-node reading."""
        markers, home = self._local_beat()
        if self.guard is not None:
            self.guard.check()
        obligation_snapshot.publish_station_reading(markers, home=home)

    def _publish(self) -> None:
        """Publish the latest beat, coalescing while shared storage is slow."""
        while not self._stop.is_set():
            self._publication_due.wait()
            self._publication_due.clear()
            if self._stop.is_set():
                return
            with self._publication_lock:
                pending, self._pending = self._pending, None
            if pending is None:
                continue
            try:
                if self.guard is not None:
                    self.guard.check()
                markers, home = pending
                obligation_snapshot.publish_station_reading(markers, home=home)
            except Exception:  # noqa: BLE001 - publication is retried next beat
                print("station-beat-publication-failure", file=sys.stderr, flush=True)
                traceback.print_exc(file=sys.stderr)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                reading = self._local_beat()
                with self._publication_lock:
                    self._pending = reading
                self._publication_due.set()
            except Exception:  # noqa: BLE001 - a missed beat is retried on the next
                print(
                    "station-beat-failure: the heartbeat could not be written",
                    file=sys.stderr,
                    flush=True,
                )
                traceback.print_exc(file=sys.stderr)
            self._stop.wait(self.beat_seconds)

    def start(self) -> None:
        """Beat once, then keep beating on its own thread."""
        if self._thread is not None:
            return
        self._publisher = threading.Thread(
            target=self._publish, name="station-beat-publisher", daemon=True
        )
        self._publisher.start()
        self._thread = threading.Thread(
            target=self._run, name="station-beat", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop requesting beats and publications, and join both threads."""
        self._stop.set()
        self._publication_due.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        if self._publisher is not None:
            self._publisher.join()
            self._publisher = None


# A census reads local processes and ownership records. One pass per minute
# bounds that cost independently of the station's faster liveness heartbeat.
CENSUS_BEAT_SECONDS = 60.0


class CensusBeat:
    """Apply the ownership census off the tick and heartbeat paths."""

    def __init__(
        self, *, home: Path, beat_seconds: float = CENSUS_BEAT_SECONDS
    ) -> None:
        self.home = home
        self.beat_seconds = beat_seconds
        self._next_due = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def beat_once(self) -> bool:
        """Stop proven orphans at most once per interval, printing each identity."""
        with self._lock:
            now = time.monotonic()
            if now < self._next_due:
                return False
            self._next_due = now + self.beat_seconds
            report = census.census(home=self.home)
            owners = {row["pid"]: row["owner"] for row in report["orphaned"]}

            def emit(result: dict) -> None:
                print(
                    "station-census: "
                    + json.dumps({**result, "owner": owners[result["pid"]]}),
                    file=sys.stderr,
                    flush=True,
                )

            census.apply_census(report, emit=emit, before_signal=emit)
            return True

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.beat_once()
            except Exception:  # noqa: BLE001 - a failed census costs one beat
                print(
                    "station-census-failure: the ownership census could not complete",
                    file=sys.stderr,
                    flush=True,
                )
                traceback.print_exc(file=sys.stderr)
            self._stop.wait(self.beat_seconds)

    def start(self) -> None:
        """Sweep immediately, then keep sweeping until the station stops."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="station-census", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop requesting census passes and wait for this pass to finish."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.beat_seconds * 2))
            self._thread = None


class LeaseBeat:
    """Renew the station's writer lease from a thread of its own.

    A tick walks every mounted project and can outlast the lease's whole stale
    window, so a renewal written between ticks is no renewal at all: for most
    of a long tick the lease reads stale, and anything that asks -- the
    supervisor's station check or a hand-run ``crew station`` -- is free to
    claim it and start a second writer beside this one.

    So the renewal runs here, beside the beat thread and on the same handful of
    seconds, and touches only the lease file: no SQLite at all, so a heartbeat
    write waiting out its busy timeout cannot hold it. When a renewal fails the
    lease names another holder, and every row this station would commit from
    then on belongs beside that successor. The loss is marked on the store's
    shared guard, which refuses those writes, and the station's loop stops.
    """

    def __init__(
        self,
        lease: HostLease,
        *,
        guard: station_store.StoreWriteGuard,
        renew_seconds: float | None = None,
    ) -> None:
        self.lease = lease
        self.guard = guard
        self.renew_seconds = (
            LEASE_RENEW_SECONDS if renew_seconds is None else renew_seconds
        )
        self._stop = threading.Event()
        self._lost = threading.Event()
        self._thread: threading.Thread | None = None

    def renew_once(self) -> bool:
        """Renew once, marking the loss and every write it refuses when it fails."""
        if self.lease.renew():
            return True
        self.guard.mark_lost(
            f"station lost its lease at {self.lease.path}; "
            "refusing to write beside its holder"
        )
        self._lost.set()
        return False

    def lost(self) -> bool:
        """Whether this station has lost its lease."""
        return self._lost.is_set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if not self.renew_once():
                    return
            except Exception:  # noqa: BLE001 - a failed read is retried, not a loss
                print(
                    "station-lease-failure: the lease could not be renewed",
                    file=sys.stderr,
                    flush=True,
                )
                traceback.print_exc(file=sys.stderr)
            self._stop.wait(self.renew_seconds)

    def start(self) -> None:
        """Renew once, then keep renewing on its own thread."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="station-lease", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop renewing."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.renew_seconds * 2))
            self._thread = None


class SweepBeat:
    """Run each session's sweep for the station, off its tick path.

    A sweep reads live runs and composes their reviews and project plan reviews.
    It may outlast a tick, so the station hands it to its own thread. A session
    already sweeping keeps one pending request when its inputs change; otherwise
    a delivery during that sweep can be missed until some later tick.

    At most ``concurrency`` sweeps run at once. A due sweep beyond the bound
    waits in arrival order, keeping the newest moment it was asked for, and a
    thread that finishes its session takes the next waiting one, so the thread
    count never passes the bound.
    """

    def __init__(
        self,
        *,
        sweep: Callable[..., Any] | None = None,
        start: Callable[[Callable[[], None]], None] | None = None,
        beat_seconds: float = SWEEP_BEAT_SECONDS,
        concurrency: int | None = None,
    ) -> None:
        self.on_report: (
            Callable[[str, str, Mapping[str, Any], file_memo.MemoCounts], None] | None
        ) = None
        self.concurrency = max(
            1, SWEEP_CONCURRENCY if concurrency is None else int(concurrency)
        )
        self._running = 0
        self._waiting: dict[tuple[str, str], datetime] = {}
        self.sweep = resumption.sweep if sweep is None else sweep
        self.beat_seconds = beat_seconds
        self._start = _start_thread if start is None else start
        self._last: dict[tuple[str, str], float] = {}
        self._in_flight: set[tuple[str, str]] = set()
        self._pending: dict[tuple[str, str], datetime] = {}
        self._lock = threading.Lock()

    def request(
        self,
        project: str,
        session: str,
        *,
        moment: datetime,
        changed: bool,
    ) -> bool:
        """Start this session's sweep when a change or the beat makes it due."""
        key = (project, session)
        stamp = moment.timestamp()
        with self._lock:
            last = self._last.get(key)
            due = changed or last is None or (stamp - last) >= self.beat_seconds
            if not due:
                return False
            if key in self._in_flight:
                # The current pass may have read this session before the
                # change arrived. Keep one follow-up pass for the newest tick.
                self._pending[key] = moment
                return False
            if key in self._waiting:
                # Already queued: the pass it waits for reads the newest tick.
                self._waiting[key] = moment
                return False
            self._last[key] = stamp
            if self._running >= self.concurrency:
                self._waiting[key] = moment
                return True
            self._in_flight.add(key)
            self._running += 1
        self._start(lambda: self._run(project, session, key, moment))
        return True

    def waiting(self) -> list[tuple[str, str]]:
        """The sessions whose due sweep waits for a free slot, oldest first."""
        with self._lock:
            return list(self._waiting)

    def _run(
        self, project: str, session: str, key: tuple[str, str], moment: datetime
    ) -> None:
        while True:
            try:
                from reckon.crew.pending_landing import retire_promoted_pointers

                with _store.one_home_reading():
                    retire_promoted_pointers(project=project, session=session)
                    with file_memo.counting() as counts:
                        report = self.sweep(
                            project,
                            session=session,
                            now=moment,
                            writer=dict(SWEEP_WRITER),
                        )
                if isinstance(report, Mapping) and self.on_report is not None:
                    self.on_report(project, session, report, counts)
                reviews = report.get("reviews") if isinstance(report, Mapping) else None
                if isinstance(reviews, Mapping):
                    for failure in reviews.get("failed") or ():
                        print(
                            f"station-sweep-run-failure: {project}/{session}/"
                            f"{failure['run_id']}: {failure['error']}",
                            file=sys.stderr,
                            flush=True,
                        )
            except Exception:  # noqa: BLE001 - one session's sweep costs one pass
                print(
                    f"station-sweep-failure: {project}/{session}: "
                    "the sweep could not complete",
                    file=sys.stderr,
                    flush=True,
                )
                traceback.print_exc(file=sys.stderr)
            with self._lock:
                pending = self._pending.pop(key, None)
                if pending is None:
                    self._in_flight.discard(key)
                    if not self._waiting:
                        self._running -= 1
                        return
                    # This thread's slot passes to the oldest waiting session.
                    key = next(iter(self._waiting))
                    moment = self._waiting.pop(key)
                    project, session = key
                    self._in_flight.add(key)
                else:
                    moment = pending
                self._last[key] = moment.timestamp()


# How often the reflex's arm reads the live fleet on its own thread. The arm is
# what decides a sweep is due, so this is the longest a delivery can wait for
# one, and it is well inside the reflex's own window because a sweep takes time
# of its own to reach the dispatch.
REFLEX_BEAT_SECONDS = 30.0

# How long a stopping station waits for a derivation it started to land. A
# derivation can run far longer than a shutdown should, so the wait is bounded
# and the duties it had not yet published are the next station's to derive.
DUTY_DRAIN_SECONDS = 10.0

# How long a stopping station has to unwind before it exits where it stands.
# Nothing a stop signal interrupts is under this process's control: a tick can
# sit in a derivation doing storage IO, a dispatcher can sit between its claim
# and its worker, and the drain joins workers one after another — none of which
# reads the stop flag, so none of which the ordered shutdown can rely on
# reaching. Measured on 15 November, two of three station restarts were still
# running 120 s after SIGTERM and needed SIGKILL, and a killed station gives
# back nothing: it orphaned seven launch claims at 13:00Z, six of them other
# sessions'. So the bound is a promise the process keeps from a thread of its
# own rather than a check the stuck path may never reach.
STATION_STOP_BOUND_SECONDS = 15.0

# How long a due reload is held for the derivations in flight to land. A reload
# replaces the image and ends every thread, so a derivation slower than the gap
# between two landings on the primary branch was ended on every reload and its
# project's duties never moved. The station keeps ticking while it holds, and
# the bound keeps one stuck derivation from pinning old code for ever.
RELOAD_HOLD_SECONDS = 900.0

# How long a deferred image waits before the proof that refused it is repeated.
# The first retry is the next poll, because a refusal that says nothing about
# the image -- a proof that timed out, a peer holding its lock -- can pass at
# once; this is the spacing a repeated deferral then waits, so an image that
# will not import is not proved again on every tick.
RELOAD_DEFERRED_RETRY_SECONDS = 60.0


class _CommitBarrier:
    """Hold tick-requested derivations while their tick writes transitions."""

    def __init__(self, duties: DutyBeat) -> None:
        self._duties = duties

    def __enter__(self) -> None:
        self._duties._begin_commit()

    def __exit__(self, *_exc: object) -> None:
        self._duties._end_commit()


class DutyBeat:
    """Derive each project's review duties on a worker of its own.

    A derivation reads the review store once per run and may outlast a tick by
    most of an hour. A run's phase transition is what wakes the session that
    owns it, so deriving duties on the tick path held every later project's
    transition behind it, and a run that finished during a long derivation woke
    no one until the following tick.

    One worker owns the derivation, so a project has at most one in flight: a
    tick that finds one running starts no second pass and leaves the duties the
    last finished derivation published in place. A change the tick saw while a
    derivation ran is carried into the next one, so a project is never left
    publishing duties read before its own transition.

    A tick-requested worker holds while its tick is committing transitions.
    Committing a project's transitions only *after* an earlier project's
    derivation had finished is what held a later project's wake back, so the
    ordering is a property of this class rather than of the order a tick
    happens to call it in: that tick's derivations begin once its transitions
    are written. Independent input refreshes read the current pointer and
    review files and publish no phase transitions, so they can proceed while
    that tick is held. An independent request also wakes an existing worker
    waiting at the barrier, preserving one derivation per project. The wait is one-sided —
    the tick never waits for a derivation — so a slow derivation cannot delay
    the pass that gates it.
    """

    def __init__(
        self,
        root: str | Path,
        *,
        guard: station_store.StoreWriteGuard | None = None,
    ) -> None:
        self.root = Path(root)
        self.guard = guard
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._changed: set[str] = set()
        self._workers: dict[str, threading.Thread] = {}
        self._commit = threading.Condition()
        self._committing = 0
        self._independent: dict[str, datetime | None] = {}
        self._quiescing = False

    def committing(self) -> _CommitBarrier:
        """Hold tick-requested derivations until the block ends."""
        return _CommitBarrier(self)

    def _begin_commit(self) -> None:
        with self._commit:
            self._committing += 1

    def _end_commit(self) -> None:
        with self._commit:
            self._committing -= 1
            if not self._committing:
                self._commit.notify_all()

    def _await_committed(
        self, project: str, moment: datetime | None
    ) -> datetime | None:
        with self._commit:
            self._commit.wait_for(
                lambda: not self._committing or project in self._independent
            )
            return self._independent.get(project, moment)

    def request(
        self,
        project: str,
        *,
        home: str | Path,
        changed: bool,
        moment: datetime | None,
        independent: bool = False,
    ) -> bool:
        """Start this project's derivation unless one is in flight or a reload waits.

        While a reload waits for the derivations in flight to land, no new one
        starts: one that started would only be ended by the reload, and starting
        them tick after tick would leave the reload nothing quiet to wait for. A
        refused change is kept, so the derivation it asked for still runs.
        """
        with self._lock:
            if self._quiescing:
                if changed:
                    self._changed.add(project)
                return False
            if independent:
                with self._commit:
                    self._independent[project] = moment
                    self._commit.notify_all()
            if project in self._in_flight:
                if changed:
                    self._changed.add(project)
                return False
            self._in_flight.add(project)
            changed = changed or project in self._changed
            self._changed.discard(project)
            worker = threading.Thread(
                target=self._run,
                kwargs={
                    "project": project,
                    "home": home,
                    "changed": changed,
                    "moment": moment,
                },
                name=f"station-duties-{project}",
                daemon=True,
            )
            self._workers[project] = worker
        worker.start()
        return True

    def in_flight(self) -> set[str]:
        """The projects whose derivation is running right now."""
        with self._lock:
            return set(self._in_flight)

    def quiesce(self) -> bool:
        """Start no new derivation; answer whether none is still in flight."""
        with self._lock:
            self._quiescing = True
            return not self._in_flight

    def resume(self) -> None:
        """Start derivations again after a reload that did not happen."""
        with self._lock:
            self._quiescing = False

    def drain(self, timeout: float | None = None) -> None:
        """Wait, bounded in total, for the derivations this station started.

        The bound covers the whole drain rather than each worker: a stopping
        station joins every derivation it started, and one bound per worker
        multiplies whatever is stuck in storage by the number of projects. A
        derivation the bound leaves running is ended by the process exiting,
        and the duties it had not published are the next station's to derive.
        """
        with self._lock:
            workers = list(self._workers.values())
        deadline = None if timeout is None else time.monotonic() + timeout
        for worker in workers:
            remaining = (
                None if deadline is None else max(0.0, deadline - time.monotonic())
            )
            worker.join(remaining)
        with self._lock:
            self._workers.clear()

    def _run(
        self,
        project: str,
        *,
        home: str | Path,
        changed: bool,
        moment: datetime | None,
    ) -> None:
        # A tick's own work follows its committed transitions. An independent
        # input reading can wake this same worker while that tick is held, and
        # supplies the current observation time rather than the queued time.
        moment = self._await_committed(project, moment)
        # The worker owns its connection: a store handle is bound to the thread
        # that opened it, and the tick keeps its own to the same database.
        store = station_store.StationStore(self.root, guard=self.guard)
        from reckon.crew.obligations import admission_coordinators_shared

        try:
            # One project's publish and its stopped-run report each resolve the
            # project's plan coordinators several times over one reading of the
            # fleet; the shared block answers all of them from one resolution.
            with _store.one_home_reading(), admission_coordinators_shared():
                station_obligations.publish(
                    store,
                    project=project,
                    home=home,
                    changed=changed,
                    now=moment,
                )
                from reckon.crew.obligations import report_unread_stopped_runs

                if report_unread_stopped_runs(
                    store, project, now=moment or datetime.now(UTC)
                ):
                    station_obligations.export_snapshot(
                        store, project=project, home=home, now=moment, force=True
                    )
        except Exception:  # noqa: BLE001 - one project's duties cost one pass
            print(
                f"station-duty-failure: {project}: the derivation could not complete",
                file=sys.stderr,
                flush=True,
            )
            traceback.print_exc(file=sys.stderr)
        finally:
            store.close()
            with self._lock:
                with self._commit:
                    self._independent.pop(project, None)
                self._in_flight.discard(project)


def _pointer_file_stamp(path: str) -> tuple[int, int]:
    """The identity a manifest or pointer file presents between two reads."""
    try:
        stat = os.stat(path)
    except (OSError, ValueError):
        return (-1, -1)
    return (stat.st_mtime_ns, stat.st_size)


def _fleet_signature(pointers: Sequence[Mapping[str, Any]]) -> tuple[Any, ...]:
    """What moved in the fleet since the last read, cheaply enough to re-read.

    A sweep walks every live run, so a read that moved in nothing must not ask
    for one. What a delivery moves is the manifest the worker writes and the
    phase its pointer records, so those identities are the signature: the rest
    of a pointer's fields churn without changing whether a review is owed.
    """
    signature = []
    for pointer in pointers:
        run_id = str(pointer.get("run_id") or "")
        if not run_id:
            continue
        signature.append(
            (
                run_id,
                str(pointer.get("phase") or ""),
                _pointer_file_stamp(str(pointer.get("manifest_path") or "")),
            )
        )
    return tuple(sorted(signature))


class ReflexBeat:
    """Arm the review reflex from a thread of its own.

    The reflex runs inside the station's tick, and the tick can spend minutes
    in one per-project refresh. A run delivering during that stage waits for
    the stage to finish before any sweep is asked for, which is how reviews
    were dispatched six to ten minutes after delivery against a two-minute
    window. So the arm runs here, on its own beat, reading the live fleet
    rather than the tick's view: a session's sweep is requested when what the
    fleet presents has moved since the last beat, and the sessions' own cadence
    covers everything else. The tick keeps its own request, so a change the
    tick reaches first is still armed at once; this thread is what keeps the
    reflex beating while the tick is held.
    """

    def __init__(
        self,
        sweeps: SweepBeat,
        *,
        beat_seconds: float = REFLEX_BEAT_SECONDS,
        clock: Callable[[], datetime] | None = None,
        pointers: Callable[[], list[dict[str, Any]]] | None = None,
        start: Callable[[Callable[[], None]], None] | None = None,
        on_beat: Callable[[datetime], None] | None = None,
    ) -> None:
        self.sweeps = sweeps
        self.beat_seconds = beat_seconds
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._list = pointers if pointers is not None else runs.list_live
        self._start = _start_thread if start is None else start
        self._on_beat = on_beat
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._signature: tuple[Any, ...] | None = None

    def arm_once(self) -> None:
        """Ask for each session's sweep when what the fleet presents has moved."""
        moment = self._clock()
        if self._on_beat is not None:
            self._on_beat(moment)
        try:
            pointers = self._list()
        except (OSError, ValueError):
            return
        signature = _fleet_signature(pointers)
        pending = signature != self._signature
        self._signature = signature
        grouped: dict[str, list[Mapping[str, Any]]] = {}
        for pointer in pointers:
            project = str(pointer.get("project") or "")
            if project and str(pointer.get("run_id") or ""):
                grouped.setdefault(project, []).append(pointer)
        for project, records in sorted(grouped.items()):
            for session in _sessions_to_sweep(records):
                self.sweeps.request(project, session, moment=moment, changed=pending)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.arm_once()
            except Exception:  # noqa: BLE001 - a missed arm is retried next beat
                print(
                    "station-reflex-failure: the reflex arm could not read the fleet",
                    file=sys.stderr,
                    flush=True,
                )
                traceback.print_exc(file=sys.stderr)
            self._stop.wait(self.beat_seconds)

    def start(self) -> None:
        """Arm once, then keep arming on its own thread."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="station-reflex", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop arming."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.beat_seconds * 2))
            self._thread = None


def _sessions_to_sweep(pointers: list[Mapping[str, Any]]) -> list[str]:
    """The sessions this host's station sweeps.

    A session's runs can be launched on more than one host, and a sweep works a
    whole session rather than a run, so the host that sweeps has to be chosen
    for the session rather than tested per run: leaving out a session with any
    run elsewhere leaves it out on every host, and no station ever resumes or
    reviews it. Exactly one host owns each session instead, decided from the
    same pointers on every host — the host holding its first-sorted live run —
    so a split session is swept once and not twice. Ownership can move while a
    session's runs change; the sweep is idempotent per run, so a session whose
    owner moves is swept twice rather than dropped.
    """
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for pointer in pointers:
        session = str(pointer.get("session") or "")
        if session and str(pointer.get("run_id") or ""):
            grouped.setdefault(session, []).append(pointer)
    owned: list[str] = []
    for session, records in sorted(grouped.items()):
        owner = min(records, key=lambda record: str(record.get("run_id") or ""))
        if not recovery_liveness._record_is_known_foreign(owner):
            owned.append(session)
    return owned


@functools.cache
def _malloc_trim() -> Any:
    """The C library's trim entry point, resolved once, or ``None`` without it.

    The tick asks for the release every pass, and a platform whose C library has
    no such symbol must not pay a lookup per tick to learn that again.
    """
    import ctypes

    try:
        library = ctypes.CDLL(None)
    except OSError:
        return None
    return getattr(library, "malloc_trim", None)


def release_freed_memory() -> bool:
    """Hand heap pages the process has already freed back to the kernel.

    The allocator keeps an emptied arena for the next request, which is the
    right trade for a program whose allocations are steady and the wrong one for
    a tick that decodes gigabytes and holds a few hundred megabytes: the arenas
    the pass freed stay resident, so RSS tracks the largest tick ever run
    instead of the memory the station still holds. ``malloc_trim`` is the C
    library's own request to return those pages; where the library does not
    offer it the call is skipped and the tick runs unchanged.

    Returns whether the release was asked for, which is what a caller on a
    platform without the call sees as ``False``.
    """
    trim = _malloc_trim()
    if trim is None:
        return False
    trim(0)
    return True


def station_lease(root: Path) -> HostLease:
    """Name the one writer on this node through the shared lease mechanism."""
    return HostLease(
        root,
        "station",
        local_host(),
        os.getpid(),
        os.environ.get("SLURM_JOB_ID", ""),
    )


#: The station value under which each project's announced reset ids are kept.
_ANNOUNCED_RESETS_KEY = "announced-resets"

#: The station value under which each project's last scratch-floor side is kept,
#: so a fleet that sits below twice the floor is announced once per crossing.
_SCRATCH_FLOOR_SIDE_KEY = "scratch-floor-side"

#: The station value under which each project's last announced login-dead lanes
#: are kept, so a broken login is announced once per crossing rather than once
#: per tick.
_LANE_LOGIN_ANNOUNCED_KEY = "lane-login-announced"

#: The station value holding when the follower registries were last pruned.
_FOLLOWER_PRUNE_KEY = "followers-pruned-at"


def _reload_note(message: str, sink: Callable[[str], None] | None = None) -> None:
    """Write one reload decision, to ``sink`` when one is given.

    A reload that holds, defers or fires changes which code the whole fleet's
    monitor runs, and a process that never reloads looks exactly like one that
    reloaded onto code that did not help. Each decision is therefore recorded,
    but where it lands depends on who is reading. A standing station owns its
    standard error and the note goes there. A session host's standard error is
    the stream its session reads as a monitor, so the host passes a sink that
    writes to its own log file, and no reload line reaches the monitor.
    """
    line = f"station-reload: {message}"
    if sink is not None:
        sink(line)
        return
    print(line, file=sys.stderr, flush=True)


class StationReloader:
    """Replace the station with a proved image from the node's runtime root."""

    def __init__(
        self,
        runtime_root: Path,
        *,
        note: Callable[[str], None] | None = None,
    ) -> None:
        self.runtime_root = runtime_root
        # Where each reload decision is written. ``None`` keeps the station's
        # own standard error; a host embedding this reloader supplies a sink
        # that writes to its log file instead.
        self.note = note
        self.import_root = Path(__file__).resolve().parents[2]
        self.source_root = Path(
            os.environ.get(SOURCE_ROOT_ENV, str(self.import_root))
        ).resolve()
        self.identity = os.environ.pop(IMAGE_IDENTITY_ENV, "") or (
            checkout_trust.running_code_identity(self.import_root / "reckon")
        )
        self.image_pin: int | None = None
        carried = os.environ.pop(IMAGE_PIN_ENV, "")
        if carried:
            try:
                candidate = int(carried)
                if checkout_trust.pin_matches_materialized_tree(
                    candidate, self.import_root
                ):
                    os.set_inheritable(candidate, False)
                    self.image_pin = candidate
            except (OSError, ValueError):
                pass
        self.window: follower_reload.ReloadWindow | None = None
        self.deferred_identity: str | None = None
        # When the deferred image's proof may be repeated, and the spacing its
        # next refusal waits. Zero means the next poll.
        self._deferred_proof_at = 0.0
        self._deferred_gap = 0.0
        self._held_since: float | None = None
        # When this station last found no reload owed. A hold is dated from here
        # rather than from the poll that noticed the code move, because a poll
        # happens only at a tick's end: a tick longer than the bound used to put
        # the deadline a whole tick past it.
        self._clear_since: float | None = None

    def start_window(self) -> None:
        """Enable the standing-service schedule around the image reloader."""
        self.window = follower_reload.ReloadWindow("station", self.identity)

    def note_reload(self, message: str) -> None:
        """Record one reload decision wherever this reloader was told to."""
        _reload_note(message, self.note)

    def poll(self, duties: DutyBeat | None = None) -> None:
        """Check committed code after a tick and re-execute when it moves.

        With ``duties`` named, a due reload first lets the derivations in flight
        land: it stops new ones and returns, and the station keeps ticking until
        a later poll finds none running or :data:`RELOAD_HOLD_SECONDS` has
        passed. The bound runs from the poll that last found no reload owed, so
        a tick several minutes long cannot move the deadline: the reload fires
        at the first poll after it expires. A reload that does not happen starts
        the derivations again.
        """
        if self.image_pin is not None:
            checkout_trust.refresh_materialized_tree_pin(
                self.image_pin, self.import_root
            )
        current = checkout_trust.source_code_identity(
            self.source_root / "reckon", source_root=self.source_root
        )
        if self.window is not None and not self.window.due(current):
            return
        due = self._reload_owed(current) or bool(
            self.window is not None and self.window.pending_request
        )
        if not due:
            self._clear_since = time.monotonic()
        if due and duties is not None and not self._quiet(duties):
            return
        try:
            if due:
                self._replace(current)
        finally:
            # Reached only when no exec happened: nothing was due, the image did
            # not import, or the exec itself failed. A hold taken for a reload
            # that is no longer due must not leave the derivations stopped.
            self._held_since = None
            self._clear_since = time.monotonic()
            if duties is not None:
                duties.resume()

    def _reload_owed(self, current: str) -> bool:
        """Whether committed code names an image this station has not taken.

        A deferred image is owed again once its proof is due to be repeated: a
        deferral that said nothing about the image must not stand until main
        moves, because the proof's retry clock can expire without a new commit.
        """
        if re.fullmatch(r"[0-9a-f]{40}", current) is None:
            return False
        if current in (checkout_trust.IDENTITY_UNKNOWN, self.identity):
            return False
        if current == self.deferred_identity:
            return time.monotonic() >= self._deferred_proof_at
        return True

    def _quiet(self, duties: DutyBeat) -> bool:
        """Whether the derivations have landed, or the hold has run out."""
        idle = duties.quiesce()
        now = time.monotonic()
        if self._held_since is None:
            self._held_since = now if self._clear_since is None else self._clear_since
            self.note_reload(
                "holding a due reload until the derivations in flight land, "
                f"for at most {RELOAD_HOLD_SECONDS:.0f}s"
            )
        return idle or now - self._held_since >= RELOAD_HOLD_SECONDS

    def _arm_deferred_proof(self) -> None:
        """Schedule the next proof of a deferred image.

        The first retry is the next poll: a proof that timed out, or one a peer
        held the image's lock for, refuses without saying anything about the
        image, and the answer can change a moment later. A deferral that repeats
        waits :data:`RELOAD_DEFERRED_RETRY_SECONDS` and then twice as long each
        time, up to the hold bound, so an image that will not import is not
        proved again on every tick.
        """
        self._deferred_proof_at = time.monotonic() + self._deferred_gap
        self._deferred_gap = min(
            max(RELOAD_DEFERRED_RETRY_SECONDS, self._deferred_gap * 2),
            RELOAD_HOLD_SECONDS,
        )

    def _replace(self, current: str) -> None:
        image, _removed, _kept, pin = checkout_trust.materialize_committed_tree(
            self.source_root, current, active_root=self.import_root
        )
        if not image.is_relative_to(self.runtime_root):
            os.close(pin)
            raise RuntimeError(f"station reload image escaped runtime root: {image}")
        imports, reason = checkout_trust.reckon_imports(image)
        if not imports:
            self.deferred_identity = current
            self._arm_deferred_proof()
            os.close(pin)
            self.note_reload(
                f"deferred the reload to {current}: its image does not import "
                f"({reason}); the station keeps running {self.identity}"
            )
            return
        self.note_reload(f"re-executing from {self.identity} onto {current}")
        environment = follower_reload.image_reexec_environment(
            self.source_root, current, pin
        )
        # The sweep thread may be between taking a node's dispatch claim and
        # starting its worker, and replacing the image would end that thread
        # and leave the claim with no worker behind it. Wait for it, bounded.
        dispatch_claims.wait_for_dispatches_in_flight()
        try:
            with (
                self.window.replacement(current)
                if self.window is not None
                else contextlib.nullcontext()
            ):
                os.execve(  # noqa: S606 - replacement keeps this station's pid
                    sys.executable,
                    follower_reload.image_reexec_argv(image),
                    environment,
                )
        except OSError:
            os.close(pin)
            raise


class _StageProgressWatch:
    """Name the project and read a running stage is inside once it overruns.

    The watch records the active project and read beside the stage while it
    runs. A station held beyond its bound therefore names the input it is
    waiting on, together with the elapsed time.

    The tick thread keeps its own store handle; this watch opens its own, the
    same way the sweep thread does, so the record is written without sharing a
    connection across threads. It writes on a change of project or read, and
    again at most every ``repeat_seconds`` so an unfinishing read keeps a fresh
    age on its record.
    """

    def __init__(
        self,
        root: str | Path,
        guard: station_store.StoreWriteGuard | None,
        *,
        stage: str,
        bound_seconds: float,
        started: float,
        clock: Callable[[], datetime] | None = None,
        poll_seconds: float = 0.5,
        repeat_seconds: float = 10.0,
    ) -> None:
        self.root = Path(root)
        self.guard = guard
        self.stage = stage
        self.bound_seconds = float(bound_seconds)
        self.started = started
        self.clock = clock or (lambda: datetime.now(tz=UTC))
        self.poll_seconds = poll_seconds
        self.repeat_seconds = repeat_seconds
        self._lock = threading.Lock()
        self._project = ""
        self._read = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def note(self, project: str, read: str) -> None:
        """Record the project and read the stage is inside from now on."""
        with self._lock:
            self._project, self._read = str(project), str(read)

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name=f"stage-watch-{self.stage}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)
            self._thread = None

    def _run(self) -> None:
        last_key: tuple[str, str] | None = None
        last_written = 0.0
        while not self._stop.wait(self.poll_seconds):
            elapsed = time.monotonic() - self.started
            if elapsed <= self.bound_seconds:
                continue
            with self._lock:
                project, read = self._project, self._read
            key = (project, read)
            now = time.monotonic()
            if key == last_key and now - last_written < self.repeat_seconds:
                continue
            if self._write(project, read, elapsed):
                last_key, last_written = key, now

    def _write(self, project: str, read: str, elapsed: float) -> bool:
        record = {
            "stage": self.stage,
            "bound_seconds": self.bound_seconds,
            "elapsed_seconds": round(elapsed, 3),
            "project": project,
            "read": read,
            "at": self.clock().astimezone(UTC).isoformat(),
        }
        store = station_store.StationStore(self.root, guard=self.guard)
        try:
            if self.guard is not None and self.guard.lost():
                return False
            store.set_station_value(
                obligation_snapshot.STATION_TICK_PROGRESS_KEY, json.dumps(record)
            )
        except Exception:  # noqa: BLE001 - a report must never stop the stage
            return False
        finally:
            store.close()
        return True


class Station:
    """Ingest, classify and publish one ordered transition pass per tick."""

    def __init__(
        self,
        store: station_store.StationStore,
        *,
        home: Path | None = None,
        projects: Callable[[], Mapping[str, Path]] = flight.mounted_project_docs,
        stall_seconds: int = 900,
        sweeps: SweepBeat | None = None,
        duties: DutyBeat | None = None,
        reflex_beat_seconds: float = REFLEX_BEAT_SECONDS,
        maintenance: Any | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.home = home or crew_home()
        self.projects = projects
        self.stall_seconds = stall_seconds
        self.clock = clock or (lambda: datetime.now(tz=UTC))
        self._stage_durations: dict[str, float] = {}
        self._timed_stage = ""
        self._stage_since: float | None = None
        self._progress_watch: _StageProgressWatch | None = None
        self._tick_started_at = ""
        # The schedule that keeps every managed repository packed. ``None``
        # leaves it off, which is what a test driving one tick wants: a pass
        # submits a scheduler job, and only the long-running service does that.
        self.maintenance = maintenance
        # Each project's duties are derived on a worker of its own, so a long
        # derivation never holds the next tick's phase transitions back.
        self.duties = (
            DutyBeat(store.root, guard=store.guard) if duties is None else duties
        )
        # The review reflex and settle detection run here, once for every
        # session on the node, rather than in each follower.
        self.sweeps = SweepBeat() if sweeps is None else sweeps
        self.sweeps.on_report = self._record_sweep_report
        # The arm that decides a sweep is due beats on a thread of its own, so a
        # tick held in a slow stage cannot hold a delivered run's review.
        self.reflex = ReflexBeat(
            self.sweeps,
            beat_seconds=reflex_beat_seconds,
            clock=self.clock,
            on_beat=self._refresh_duties,
        )
        # The home this station's rows describe. A follower reads this store
        # only when its own home is the same one, because a store built from
        # another home holds another fleet's rows.
        self.store.set_station_value(station_store.CREW_HOME_KEY, str(self.home))

    def _refresh_duties(self, moment: datetime) -> None:
        """Probe duty inputs on the independent beat, even while a tick is slow.

        Each project's existing worker owns its input reading and publication;
        the beat only requests it, so one slow project cannot hold the others.
        A project with stored rows remains covered after its mount disappears.
        The tick owns a first derivation; the independent path refreshes an
        answer already retained locally or in a published snapshot.
        """
        store = station_store.StationStore(self.store.root, guard=self.store.guard)
        try:
            projects = set(self.projects()) | store.recorded_projects()
            retained = {
                str(document.get("project") or "")
                for row in store.obligation_rows()
                if (document := station_obligations.stored_document(row)) is not None
            }
            projects = {
                project
                for project in projects
                if project in retained
                or obligation_snapshot.station_snapshot_path(
                    project, home=self.home
                ).is_file()
                or obligation_snapshot.snapshot_dir(project).is_dir()
            }
        finally:
            store.close()
        for project in sorted(projects - {""}):
            self.duties.request(
                project,
                home=self.home,
                changed=False,
                moment=moment,
                independent=True,
            )

    def _record_sweep_report(
        self,
        project: str,
        session: str,
        report: Mapping[str, Any],
        counts: file_memo.MemoCounts | None = None,
    ) -> None:
        """Record the sweep's failures, and what the pass itself recomputed.

        The counts answer the same question the tick's do, for the pass that
        runs on its own thread: a sweep asked for the same plans twice in a row
        must be able to say it was served from cache rather than parsed again.
        """
        # The sweep thread owns its connection; the tick and heartbeat keep
        # their own handles to the same guarded store.
        store = station_store.StationStore(self.store.root, guard=self.store.guard)
        try:
            station_obligations.record_sweep_report(store, project, session, report)
            reading = {
                "project": project,
                "session": session,
                "finished_at": self.clock().astimezone(UTC).isoformat(),
            }
            if counts is not None:
                reading["memo_counts"] = counts.summary()
            store.set_station_value(
                obligation_snapshot.STATION_LAST_SWEEP_KEY, json.dumps(reading)
            )
        finally:
            store.close()

    def _enter(self, stage: str, *, started: datetime | None = None) -> None:
        """Record the stage this tick has entered, and its start when it opens.

        The stage is what a reader names when the tick outlives the stale
        window, and the start is what makes the tick's age measurable at all.
        Both are written before the work they name rather than after it, so a
        stage a reader sees is the stage the tick has not yet finished.
        """
        # Any watch armed by the prior stage ends with it: the record it was
        # writing names work the tick has finished.
        self._stop_progress_watch()
        timer = time.monotonic()
        if started is not None:
            self._stage_durations = {}
            self._tick_started_at = started.astimezone(UTC).isoformat()
            self.store.set_station_value(
                obligation_snapshot.STATION_TICK_STARTED_AT_KEY,
                self._tick_started_at,
            )
        else:
            self._measure_stage(timer)
        self._timed_stage, self._stage_since = stage, timer
        self.store.set_station_value(obligation_snapshot.STATION_TICK_STAGE_KEY, stage)

    def _arm_progress_watch(self) -> None:
        """Watch the stage now running, and name its project and read on overrun.

        The watch is armed from the tick thread but writes from a thread and a
        store handle of its own, so a stage that blocks on one read still
        publishes the project and read it is inside.
        """
        self._stop_progress_watch()
        if self._stage_since is None:
            return
        watch = _StageProgressWatch(
            self.store.root,
            self.store.guard,
            stage=self._timed_stage,
            bound_seconds=REFRESH_STAGE_BOUND_SECONDS,
            started=self._stage_since,
            clock=self.clock,
        )
        watch.start()
        self._progress_watch = watch

    def _stop_progress_watch(self) -> None:
        """End the stage's watch, if one is armed."""
        watch, self._progress_watch = self._progress_watch, None
        if watch is not None:
            watch.stop()

    def _note_read(self, project: str, read: str) -> None:
        """Name the project and read the running stage is about to pay on."""
        watch = self._progress_watch
        if watch is not None:
            watch.note(project, read)

    def _measure_stage(self, timer: float) -> None:
        """Accumulate elapsed time independently of wall-clock adjustments."""
        if self._stage_since is not None:
            elapsed = timer - self._stage_since
            self._stage_durations[self._timed_stage] = (
                self._stage_durations.get(self._timed_stage, 0.0) + elapsed
            )

    def _record_finished_tick(
        self, finished: str, counts: file_memo.MemoCounts | None = None
    ) -> None:
        """Replace the completed measurement as one bounded station record.

        ``counts`` are the memo answers this tick was served, per kind, so a
        reader can tell a pass that recomputed a derivation from one that was
        answered from cache. The reading carries counts only when the tick ran
        inside a :func:`reckon.file_memo.counting` scope; a caller driving the
        pass outside one records none rather than a fabricated zero.
        """
        self._stop_progress_watch()
        self._measure_stage(time.monotonic())
        if not self._stage_durations:
            # The pass never entered a stage, so it has no duration to publish.
            return
        slowest = max(self._stage_durations, key=self._stage_durations.get)
        record = {
            "started_at": self._tick_started_at,
            "finished_at": finished,
            "stage_durations_seconds": self._stage_durations,
            "duration_seconds": sum(self._stage_durations.values()),
            "slowest_stage": slowest,
            "slowest_stage_seconds": self._stage_durations[slowest],
        }
        if counts is not None:
            record["memo_counts"] = counts.summary()
        self.store.set_station_value(
            obligation_snapshot.STATION_LAST_TICK_KEY,
            json.dumps(record),
        )
        self._stage_since = None

    def _due_reset_events(
        self, project: str, moment: datetime
    ) -> tuple[list[dict[str, Any]], set[str]]:
        """The limit resets now due in one project, as station events.

        A reset announced to the orchestrator group reached a pane only through
        the project's producer stream, which no station-fed pane reads, so the
        row was written and nobody drew it. The station folds the same due
        resets, through the same reader the producer uses, into the events it
        publishes. The ids it has announced are kept in the station store, so a
        restarted station does not wake the fleet with a reset it already
        announced, and the reader's own horizon bounds a fresh store.
        """
        from reckon.crew import lift_watch

        seen = self._announced_resets(project)
        rows: list[dict[str, Any]] = []
        try:
            announced = lift_watch.sweep_resets(
                project,
                seen=seen,
                now=moment,
                append=lambda _path, new: rows.extend(dict(row) for row in new),
            )
        except Exception as error:  # noqa: BLE001 - one bad read costs one reset
            print(f"station-reset-failure: {project}: {error}", flush=True)
            return [], seen
        for row in rows:
            row["audience"] = str(row.get("session") or "*")
            row["duty"] = ticker.transition_class(None, lift_watch.LIMIT_RESET)
        return rows, set(announced)

    def _announced_resets(self, project: str) -> set[str]:
        raw = self.store.station_value(f"{_ANNOUNCED_RESETS_KEY}:{project}")
        try:
            value = json.loads(raw) if raw else []
        except ValueError:
            value = []
        return (
            {str(item) for item in value if item} if isinstance(value, list) else set()
        )

    def _remember_announced_resets(self, project: str, announced: set[str]) -> None:
        self.store.set_station_value(
            f"{_ANNOUNCED_RESETS_KEY}:{project}", json.dumps(sorted(announced))
        )

    def _due_scratch_floor_events(
        self, project: str, moment: datetime
    ) -> tuple[list[dict[str, Any]], str]:
        """The scratch-floor crossing now due, as one fleet-wide station event.

        Every session's dispatches stop when the scratch filesystem reaches its
        floor, and until now nothing told a coordinator that the space was
        shrinking: the refusal named the owners only after the fleet had already
        stalled. The station folds the same reading the refusal raises on, at
        twice the floor, and publishes one row when the space crosses downward
        and one when it recovers. The side it last announced is kept in the
        station store, so a fleet sitting below the threshold speaks once rather
        than on every tick.
        """
        from reckon.crew import scratch_headroom_watch

        seen = self.store.station_value(f"{_SCRATCH_FLOOR_SIDE_KEY}:{project}") or None
        rows: list[dict[str, Any]] = []
        try:
            side = scratch_headroom_watch.sweep(
                project,
                seen=seen,
                now=moment,
                append=lambda _path, new: rows.extend(dict(row) for row in new),
            )
        except Exception as error:  # noqa: BLE001 - one bad read costs one row
            print(f"station-scratch-floor-failure: {project}: {error}", flush=True)
            return [], seen or ""
        for row in rows:
            row["audience"] = "*"
            row["duty"] = ticker.transition_class(None, str(row.get("to_state") or ""))
        return rows, side

    def _remember_scratch_floor_side(self, project: str, side: str) -> None:
        self.store.set_station_value(f"{_SCRATCH_FLOOR_SIDE_KEY}:{project}", side)

    def _due_lane_login_events(
        self, project: str, moment: datetime
    ) -> tuple[list[dict[str, Any]], list[str], bool]:
        """The lane login crossings now due, as fleet-wide station events.

        A lane whose stored login refused a launch cannot serve, and until a
        pane is told, every session keeps queueing work at it and reading the
        failures as the nodes' own. The record the launcher writes is already
        durable; this folds its crossings into the station's published events,
        one row when a lane is newly dead and one when it is routable again.
        The lanes last announced are kept in the station store, so a login that
        stays broken speaks once rather than on every tick.
        """
        from reckon.crew import lane_login_watch

        raw = self.store.station_value(f"{_LANE_LOGIN_ANNOUNCED_KEY}:{project}")
        try:
            seen = json.loads(raw) if raw else []
        except ValueError:
            seen = []
        if not isinstance(seen, list):
            seen = []
        rows: list[dict[str, Any]] = []
        try:
            announced = lane_login_watch.announce(
                project,
                seen=[str(name) for name in seen if name],
                append=lambda _path, new: rows.extend(dict(row) for row in new),
            )
        except Exception as error:  # noqa: BLE001 - one bad read costs one row
            print(f"station-lane-login-failure: {project}: {error}", flush=True)
            return [], [str(name) for name in seen if name], False
        for row in rows:
            row["audience"] = "*"
            row["duty"] = ticker.transition_class(None, str(row.get("to_state") or ""))
        return rows, announced, [str(name) for name in seen if name] != announced

    def _remember_lane_login_announced(self, project: str, lanes: list[str]) -> None:
        self.store.set_station_value(
            f"{_LANE_LOGIN_ANNOUNCED_KEY}:{project}", json.dumps(sorted(lanes))
        )

    def _prune_released_followers(self, moment: datetime) -> list[dict[str, Any]]:
        """Remove each project's registrations for sessions that ended long ago.

        Called from the tick's maintenance stage, never from a read path: the
        sweep takes each registration's lock before unlinking it, and doing that
        on a read path races a follower opening the same path. The sweep's own
        non-blocking lock is the liveness check — a held lock means a follower
        is delivering now, whatever its file's age — so only a registration
        feeding an ended session and older than a day is a candidate at all.

        The registries grow one file per session that has ever followed a
        project, which no single session's change announces, so the pass is due
        on the station's own hourly clock rather than on a fleet change.
        """
        last = self.store.station_value(_FOLLOWER_PRUNE_KEY)
        if last is not None:
            previous = parse_utc(last)
            if (
                previous is not None
                and moment.timestamp() - previous.timestamp()
                < FOLLOWER_PRUNE_BEAT_SECONDS
            ):
                return []
        removed: list[dict[str, Any]] = []
        for project in sorted(self.projects()):
            removed.extend(
                follower_registration.sweep_released_followers(
                    project,
                    stale_after_seconds=FOLLOWER_REGISTRATION_RETENTION_SECONDS,
                    now=moment.timestamp(),
                )
            )
        self.store.set_station_value(
            _FOLLOWER_PRUNE_KEY, moment.astimezone(UTC).isoformat()
        )
        for entry in removed:
            print(
                f"station-pruned-follower: {entry['project']}/{entry['session']}: "
                f"{entry['path']}",
                flush=True,
            )
        return removed

    def tick(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Run one pass, then hand whatever the store freed back to the kernel."""
        try:
            # The pass's own work is measured here rather than from the
            # process's totals: a tick and a sweep pass share the interpreter,
            # and each must report the answers it paid for. The scope opens
            # outside the operational read that lists the live pointers,
            # because that listing decodes a pointer record for every run and
            # the tick paid for it. It closes before the tick is recorded, so
            # the counts describe derivation rather than the record written
            # after it.
            # The measurement belongs to this pass alone. A pass that never
            # enters a stage measured nothing, and recording the previous
            # tick's stages against it would publish a duration it did not run.
            self._stage_durations = {}
            # The pass classifies every pointer and derives every project from
            # the same two readings: the run store's stamp and the queue of
            # promotion requests. Each was taken again for every run and every
            # session the pass judged, and neither moves while nothing writes
            # them. So the pass takes each once — the same stamp and the same
            # queue for every reader inside it — and the writes the pass makes
            # itself clear them for the reads that follow.
            with (
                file_memo.counting() as counts,
                _store.one_home_reading(),
                run_store.one_store_stamp(),
                promotion_requests.one_request_reading(),
            ):
                published = self._tick(now=now)
            finished = self.clock().astimezone(UTC).isoformat()
            self._record_finished_tick(finished, counts)
            self.store.set_station_value(
                obligation_snapshot.STATION_TICK_FINISHED_AT_KEY, finished
            )
            return published
        finally:
            # A pass that raised before its next stage left the stage watch
            # running; the watch belongs to this pass, so it ends here whatever
            # the pass did.
            self._stop_progress_watch()
            # After the pass, not inside it: a tick is the largest allocation
            # the station makes, and the allocator keeps the arenas it frees
            # the moment they empty. Unreleased, RSS tracks the largest decode
            # any tick has run rather than the memory the station still holds,
            # and that ratchet is what drove the fleet job to its cgroup limit.
            # A raising pass still frees its memory, so the release lives in the
            # finally and never in the returns below.
            release_freed_memory()

    @operational_read
    def _tick(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Run one pass, publishing every new transition it observed."""
        return self._tick_work(now or self.clock())

    def _tick_work(self, moment: datetime) -> list[dict[str, Any]]:
        """Publish every new transition, then move the heartbeat."""
        stages = obligation_snapshot.STATION_TICK_STAGES
        self._enter(stages[0], started=moment)
        self.store.tick(home=self.home)
        self._enter(stages[1])
        # The rows this pass classified, or validated for reuse, serve the
        # live-work reading below, which would otherwise classify every
        # terminal run a second time in the same tick.
        classified: dict[str, tuple[str, dict[str, Any] | None]] = {}
        verdicts = self.store.classify_tick(
            now_seconds=moment.timestamp(),
            stall_seconds=self.stall_seconds,
            rows=classified,
        )
        # The heartbeat moves before anything is published, because every
        # snapshot this pass exports carries the heartbeat it reads: a station
        # that beat only at the end would hand its first reader the previous
        # station's beat, or none at all, and read as stopped while it started.
        self._enter(stages[2])
        self.store.heartbeat(now=moment)
        pointers = {
            str(record.get("run_id") or ""): record
            for record in self.store.pointer_fields().values()
        }
        project_names = (
            set(self.projects())
            | self.store.recorded_projects()
            | {str(value.get("project") or "") for value in verdicts.values()}
            | {str(value.get("project") or "") for value in pointers.values()}
        )
        published: list[dict[str, Any]] = []
        # Every project's refresh and export happens in this one stage, because
        # it is the stage the night's slow ticks spent their time in: a reader
        # that names it says the station is walking a project, not that it died.
        self._enter(stages[3])
        # The refresh is the stage that overruns on a loaded fleet, so it is the
        # one watched: past its bound it publishes the project and read it is
        # inside rather than leaving a reader with a stage name and an age.
        self._arm_progress_watch()
        # Phase transitions are committed for every project before any session's
        # review duties are derived. A derivation can run for tens of minutes
        # inside one project, and a run's transition is what wakes the session
        # that owns it, so committing a project's transitions only after every
        # earlier project's derivation had finished held the later projects'
        # wakes behind work that has nothing to do with them.
        derivations: list[tuple[str, list[Mapping[str, Any]], bool]] = []
        with self.duties.committing():
            for project in sorted(project_names - {""}):
                current = {
                    run_id: verdict
                    for run_id, verdict in verdicts.items()
                    if str(pointers.get(run_id, {}).get("project") or "") == project
                }
                self._note_read(project, "recorded-fleet")
                known = self.store.recorded_fleet(project)
                # A run first seen by this station is inventory. The producer's
                # fold represents an unknown run as a dispatched arrival, then
                # its actual verdict as a second row; the station records that
                # verdict as its baseline before asking the same fold for changes.
                for run_id, verdict in current.items():
                    if run_id not in known:
                        known[run_id] = dict(verdict)
                self._note_read(project, "fleet-transitions")
                folded, next_known = recovery.fleet_transitions(
                    known,
                    current,
                    ledger_run_ids=recovery_watch._ledger_run_id_reader(project),
                    handovers=recovery_watch.handover_run_ids(project),
                )
                project_pointers = [
                    pointer
                    for pointer in pointers.values()
                    if str(pointer.get("project") or "") == project
                ]
                events: list[dict[str, Any]] = []
                for snapshot, previous, state, counts in folded:
                    event = recovery._watch_transition(
                        project,
                        kind="transition",
                        snapshot=snapshot,
                        previous=previous,
                        current=state,
                        counts=counts,
                        spend_runs=project_pointers,
                        rate_statuses={},
                    )
                    event["audience"] = str(event.get("session") or "*")
                    event["duty"] = ticker.transition_class(previous, state)
                    events.append(event)
                resets, announced = self._due_reset_events(project, moment)
                events.extend(resets)
                floor_rows, floor_side = self._due_scratch_floor_events(project, moment)
                events.extend(floor_rows)
                login_rows, login_announced, login_changed = (
                    self._due_lane_login_events(project, moment)
                )
                events.extend(login_rows)
                self._note_read(project, "record-tick")
                self.store.record_tick(project, events, next_known, at=moment)
                if resets:
                    self._remember_announced_resets(project, announced)
                if floor_side:
                    self._remember_scratch_floor_side(project, floor_side)
                if login_changed:
                    self._remember_lane_login_announced(project, login_announced)
                published.extend(events)
                # The reading a pane's settle is judged by, written on every tick
                # rather than on change: a pane settles on emptiness, and a quiet
                # fleet is exactly the case that publishes no transition.
                project_live, unowned, live_sessions = (
                    station_subscriber.live_work_populations(
                        project_pointers, classified=classified
                    )
                )
                station_subscriber.record_live_work(
                    self.store,
                    project,
                    at=moment,
                    project_live=project_live,
                    unowned=unowned,
                    sessions=live_sessions,
                )
                derivations.append((project, project_pointers, bool(events)))
        # Each session's duties are derived from the same fleet reading this
        # tick committed, and derived on the station's own worker: a derivation
        # can run for tens of minutes, and a run that finishes during one still
        # wakes its session on this tick rather than the next.
        for project, project_pointers, changed in derivations:
            self._note_read(project, "publish-duties")
            station_obligations.publish(
                self.store,
                project=project,
                home=self.home,
                changed=changed,
                now=moment,
                submit=self.duties.request,
            )
            # The sweep's two passes run for every session this host owns, on
            # a change and on the beat, so a hold or a declared
            # wait that ends while the fleet is quiet is still resumed, and a
            # settled run is still reviewed.
            for session in _sessions_to_sweep(project_pointers):
                self.sweeps.request(
                    project,
                    session,
                    moment=moment,
                    changed=changed,
                )
        self._enter(stages[4])
        self.store.sweep_retention(now=moment)
        self._prune_released_followers(moment)
        # The repositories this fleet manages are packed here rather than on a
        # user timer: this cluster refuses lingering, so a timer stops at logout
        # while the station runs for as long as the fleet does. The sweep holds
        # its own hourly beat and submits a job per repository that is due.
        if self.maintenance is not None:
            for row in self.maintenance.run(self.projects(), moment=moment):
                print(f"station-maintenance: {row}", flush=True)
        return published


class StopBound:
    """Hold a stopping station to the bound its shutdown is promised.

    The ordered shutdown waits on work this process did not start and cannot
    interrupt — a derivation reading storage, a dispatcher between its claim
    and its worker — so the flag a signal sets is only read by paths that are
    running. When they are not, the shutdown never begins, which is how a
    SIGTERM came to be ignored for 120 s and answered with SIGKILL.

    The bound is therefore enforced from a thread no blocked path holds, and it
    does the two things a killed station cannot: it hands back the claims this
    process published and never reached a worker, and it exits. The ordered
    shutdown keeps whatever time it has left up to the bound; one that finishes
    first cancels the thread, so a clean stop is never cut short by it.
    """

    def __init__(
        self,
        bound: float = STATION_STOP_BOUND_SECONDS,
        *,
        exit: Callable[[int], None] = os._exit,
        release: Callable[[], tuple[str, ...]] | None = None,
    ) -> None:
        self.bound = bound
        self._exit = exit
        self._release = release or dispatch_claims.release_unlaunched_claims
        self._unwound = threading.Event()
        self._timer: threading.Timer | None = None

    def arm(self) -> None:
        """Start the bound."""
        if self._timer is not None:
            return
        self._timer = threading.Timer(self.bound, self._enforce)
        self._timer.daemon = True
        self._timer.start()

    def unwound(self) -> None:
        """Record that the ordered shutdown finished inside the bound."""
        self._unwound.set()
        if self._timer is not None:
            self._timer.cancel()

    def _enforce(self) -> None:
        if self._unwound.is_set():
            return
        released = self._release()
        print(
            f"station-stop: the shutdown did not finish in {self.bound:g}s; "
            f"exiting with {len(released)} unlaunched claim(s) handed back",
            file=sys.stderr,
            flush=True,
        )
        self._exit(0)


def run_station(
    *,
    interval: float = 1.0,
    once: bool = False,
    store: station_store.StationStore | None = None,
    station_instance: Station | None = None,
    lease: HostLease | None = None,
    beat_seconds: float | None = None,
    renew_seconds: float | None = None,
    census_sweep: bool = False,
) -> None:
    """Run the node's single station until stopped or one requested tick ends.

    ``census_sweep`` opts this station into stopping proven orphans. It is off
    unless a caller asks for it: signalling a process is a destructive act, so
    no station run takes it as a side effect of starting.

    A single pass propagates its tick failure to the caller. A completed tick
    records its finish in the store, so success has a positive completion marker.
    """
    from reckon.crew import repository_maintenance
    from reckon.crew.dispatch_launch import _adopt_launched_workers_from_reexec

    _adopt_launched_workers_from_reexec()
    if store is None:
        store = station_store.StationStore.at_runtime_root()
    stopping = False
    stop_bound = StopBound()

    def stop(_signum: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True
        # The shutdown this flag asks for is only reached by a loop that is
        # between ticks, so the bound starts here rather than in that loop.
        stop_bound.arm()

    if lease is None:
        lease = station_lease(store.root)
    previous_holder = lease.holder()
    if previous_holder is not None and previous_holder.host == local_host():
        try:
            os.kill(previous_holder.pid, 0)
        except ProcessLookupError:
            if not lease.release_holder(previous_holder):
                raise StationHeldError(
                    f"station at {lease.path} changed holder before takeover"
                ) from None
    if not lease.claim():
        holder = lease.holder()
        identity = (
            f"{holder.host} pid {holder.pid}"
            if holder is not None
            else "unknown holder"
        )
        raise StationHeldError(f"station at {lease.path} is held by {identity}")
    with store:
        # A station hosted off the main thread cannot be signalled -- the stop
        # handler installs only in the interpreter's main thread -- so a caller
        # that runs it elsewhere keeps the handlers it already has.
        previous = (
            {
                signum: signal.signal(signum, stop)
                for signum in (signal.SIGINT, signal.SIGTERM)
            }
            if threading.current_thread() is threading.main_thread()
            else {}
        )
        beat: StationBeat | None = None
        renewal: LeaseBeat | None = None
        census_beat: CensusBeat | None = None
        station: Station | None = None
        try:
            station = (
                Station(
                    store,
                    maintenance=repository_maintenance.MaintenanceSweep(
                        clock=lambda: datetime.now(tz=UTC)
                    ),
                )
                if station_instance is None
                else station_instance
            )
            reloader = StationReloader(store.root)
            start_window = getattr(reloader, "start_window", None)
            if start_window is not None:
                start_window()
            # Both threads start before the first tick, so a station whose
            # opening tick is slow is never read as one that never started, and
            # its lease never lapses while that tick runs.
            beat = StationBeat(
                store.root,
                clock=station.clock,
                guard=store.guard,
                beat_seconds=beat_seconds,
            )
            beat.start()
            renewal = LeaseBeat(lease, guard=store.guard, renew_seconds=renew_seconds)
            renewal.start()
            # The reflex's arm starts beside the beat, so a station whose first
            # tick is slow still reviews a run delivered during it.
            station.reflex.start()
            if census_sweep:
                census_beat = CensusBeat(home=station.home)
                census_beat.start()
            while not stopping:
                if renewal.lost():
                    break
                try:
                    station.tick()
                    window = getattr(reloader, "window", None)
                    if window is not None:
                        window.exported()
                except station_store.StationLeaseLostError as lost:
                    raise StationHeldError(
                        f"station lost its lease at {lease.path}: {lost}"
                    ) from None
                except Exception as error:
                    if once:
                        raise
                    print(
                        f"station-tick-failure: {error}",
                        file=sys.stderr,
                        flush=True,
                    )
                    traceback.print_exc(file=sys.stderr)
                if renewal.lost():
                    break
                if once:
                    break
                reloader.poll(station.duties)
                time.sleep(interval)
            if renewal.lost():
                raise StationHeldError(f"station lost its lease at {lease.path}")
        finally:
            if census_beat is not None:
                census_beat.stop()
            if station is not None:
                # Stop the requester before draining the workers it can start.
                station.reflex.stop()
                # A derivation in flight writes the duties a reader sees next,
                # so a stopping station gives it a bounded moment to land.
                station.duties.drain(timeout=DUTY_DRAIN_SECONDS)
            if renewal is not None:
                renewal.stop()
            if beat is not None:
                beat.stop()
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            # A dispatcher thread caught between its claim and its worker dies
            # with this process whatever the shutdown did, so the claims it
            # published are handed back here as well as at the bound: a claim
            # with no worker is a run nothing can relaunch until its holder is
            # read as dead, and nothing else in this process is left to do it.
            dispatch_claims.release_unlaunched_claims()
            lease.release()
            stop_bound.unwound()
