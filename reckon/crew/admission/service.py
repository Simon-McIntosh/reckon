"""Admission service lifetime, locking and code reload."""

from __future__ import annotations

from reckon.node_exclusive_lock import exclusive_lock

from . import landing as _landing
from . import release as _release
from . import selection as _selection
from . import verdicts as _verdicts
from .shared import (
    _TRUSTED_CODE_STAMPS,
    ADMIT_LOCK_NAME,
    ADMIT_MEMORY_BOUND_BYTES,
    DEFAULT_ADMIT_INTERVAL_SECONDS,
    UTC,
    Any,
    Callable,
    Mapping,
    Path,
    contextmanager,
    datetime,
    os,
    runs,
    sys,
    threading,
    time,
)


def _now() -> datetime:
    return datetime.now(UTC)


def _utc_now() -> str:
    return _now().isoformat()


def _admit_lock_path() -> Path:
    return runs.crew_home() / "locks" / ADMIT_LOCK_NAME


@contextmanager
def _admit_lock():
    """Serialise two admission passes so one queued run launches once."""
    with exclusive_lock(_admit_lock_path()):
        yield


def _admitting_pass_identity() -> dict[str, Any]:
    """The admission pass that has taken a request, as its handover records it.

    The handover outlives the queued pointer, so it is the only place a launch
    that loses its pointer can learn which pass launched it, on which process,
    from which checkout.
    """
    import socket

    return {
        "pid": os.getpid(),
        "pid_start_time": runs._process_start_time(os.getpid()),
        "host": socket.gethostname(),
        "at": _utc_now(),
        "code": _admit_code_stamp(),
    }


def _admit_code_stamp() -> str:
    """The content identity of the checkout the admission service would run.

    The same identity the followers compute, so a commit that changes no file
    under ``reckon/`` moves nothing here and re-executes nothing.
    """
    from reckon.crew.follower_registration import follower_code_stamp

    return follower_code_stamp()


def _source_root() -> Path:
    """The sys.path root that supplied this imported package.

    The followers' reloader resolves its checkout the same way, so both name
    one root rather than each counting its own way up the tree. This module
    sits in a subpackage, where counting parents stops at ``reckon/`` -- the
    package directory, which is not a checkout and reads as clean and
    importable wherever it is asked.
    """
    from reckon.crew_follow_commands import _import_root

    return _import_root(sys.modules[__name__])


def _checkout_code_is_trusted() -> bool:
    """Whether the checkout's current code may be loaded and run.

    The same trusted-checkout test the followers' reloader uses: clean under
    ``reckon/`` against ``HEAD`` and importable. A tree mid-merge refuses, so a
    running service is never replaced by code a half-finished edit produced.
    """
    from reckon import checkout_trust

    stamp = _admit_code_stamp()
    root = Path(os.environ.get("RECKON_FOLLOWER_SOURCE_ROOT", str(_source_root())))
    dirty, _detail = checkout_trust.tracked_reckon_tree_is_dirty(root)
    if dirty:
        return False
    key = (str(root), stamp)
    remembered = _TRUSTED_CODE_STAMPS.get(key)
    if remembered is not None:
        return remembered
    verdict = checkout_trust.moved_checkout_is_trustworthy(root)
    if (
        not verdict.dirty
        and stamp != checkout_trust.IDENTITY_UNKNOWN
        and not isinstance(
            verdict.detail,
            (checkout_trust.ImportProbeTimedOut, checkout_trust.ImportProofPending),
        )
    ):
        _TRUSTED_CODE_STAMPS.clear()
        _TRUSTED_CODE_STAMPS[key] = verdict.trusted
    return verdict.trusted


def _reexec_into_current_code() -> None:
    """Replace this process with a fresh image of the checkout's current code.

    ``os.execve`` reuses the process, so the supervisor that declared this
    service need not restart it: the same pid continues on the code now on
    disk. The launcher leads with the sys.path root that supplied this import,
    so the replacement loads the checkout rather than whatever argv[0] named.
    """
    from reckon import checkout_trust
    from reckon.crew import dispatch_claims, follower_reload

    imported_root = _source_root()
    source_root = Path(
        os.environ.get("RECKON_FOLLOWER_SOURCE_ROOT", str(imported_root))
    )
    pin = None
    root = imported_root
    environment = dict(os.environ)
    if source_root != imported_root:
        current = _admit_code_stamp()
        root, _removed, _kept, pin = checkout_trust.materialize_committed_tree(
            source_root, current, active_root=imported_root
        )
        imports, reason = checkout_trust.reckon_imports(root)
        if not imports:
            os.close(pin)
            raise RuntimeError(f"admission reload image does not import: {reason}")
        environment = follower_reload.image_reexec_environment(
            source_root, current, pin
        )
    launcher = f"import sys; sys.path.insert(0, {str(root)!r}); from reckon.cli import main; main()"
    # A replacement must not cut off the thread between claiming and launching.
    dispatch_claims.wait_for_dispatches_in_flight()
    try:
        os.execve(
            sys.executable,
            [sys.executable, "-c", launcher, *sys.argv[1:]],
            environment,
        )
    finally:
        if pin is not None:
            os.close(pin)


def _pause(seconds: float) -> None:
    """Wait out the interval between two admission passes."""
    time.sleep(seconds)


def resident_bytes() -> int | None:
    """This process's resident set size, read from its own ``/proc`` record.

    ``None`` means the record could not be read, which the pass reading carries
    as ``None`` rather than as a measured zero: a reader of the verdict log can
    then tell an unreadable figure from a small one.
    """
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        return None
    return None


def memory_bound_bytes() -> int:
    """The resident figure a pass must end at or below.

    ``RECKON_ADMIT_MEMORY_BOUND_BYTES`` lowers it, which is how a test drives a
    pass over the bound on a workstation whose working set is far under the
    stated figure; a value that is not a positive integer leaves the stated
    bound in force, because an unreadable override is not a reason to unbound a
    service.
    """
    raw = os.environ.get("RECKON_ADMIT_MEMORY_BOUND_BYTES", "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if value > 0:
            return value
    return ADMIT_MEMORY_BOUND_BYTES


def _landings_in_flight(promotions: Any, worker: Any) -> int:
    """How many landings the pass overlaps: its own threads plus the worker.

    A composer may supply a stand-in for either collaborator — a test harness
    that runs the pass without a scheduler, or a service started with no
    landing worker — so each is asked what it reports and contributes nothing
    when it reports no such state. A stand-in runs no landing thread, which is
    the figure a pass row wants, not a missing measurement.
    """
    live = getattr(promotions, "live_count", None)
    count = int(live()) if callable(live) else 0
    return count + (1 if getattr(worker, "busy", False) else 0)


def _close_pass_memory(result: dict[str, Any]) -> int | None:
    """Record what a pass leaves held, drop what it can, and read the resident set.

    A pass decodes pointer records, run documents and plan text, then frees
    them; the allocator keeps the emptied arenas, so without this the resident
    set tracks the largest pass ever run rather than the memory the service
    still holds. Several stores the pass fills outlive the pass as well, and
    they are the ones that set the figure: they are the cross-pass caches that
    save re-parsing, so they are kept while the service is inside its bound and
    given up only when keeping them is not affordable.

    A pass that ends above the bound names the largest of those stores, each
    with the bytes it holds, on its own row, and then drops them; the row also
    records the figure before and after that release, so a reading over the
    bound that the release could not bring down names what it is still holding
    rather than only reporting a number.
    """
    import gc

    from reckon.crew.station import release_freed_memory

    from . import retained

    bound = memory_bound_bytes()
    gc.collect()
    release_freed_memory()
    resident = resident_bytes()
    result["memory_bound_bytes"] = bound
    result["resident_bytes"] = resident
    if resident is None or resident <= bound:
        return resident
    result["retained_holders"] = retained.largest_holdings()
    # The gap between the resident set and what the named stores account for is
    # named rather than hidden: a figure far above the holders says the
    # resident set is not retained data, so the next reader looks at what the
    # pass and its threads allocate rather than at a cache that could be dropped.
    result["resident_unattributed_bytes"] = max(0, resident - retained.total_bytes())
    release = retained.release_all()
    gc.collect()
    release_freed_memory()
    after = resident_bytes()
    result["resident_bytes"] = after
    result["memory_release"] = {
        "bound_bytes": bound,
        "before_bytes": resident,
        "after_bytes": after,
        **release,
    }
    return after


def node_disk_admission_hold(project: str | None = None) -> dict[str, Any] | None:
    """The disk hold a queued request waits under, or None.

    Two nodes can sit under a launch: the fleet node every worker lives on, and
    the node the placement reservation was granted, which is a different node
    when the fleet is held on one node and workers run as steps of an
    allocation elsewhere. Both publish the same reading, so both are held the
    same way, and the queue waits while either is below the reserve.
    """
    hold = _fleet_node_disk_hold()
    if hold is not None:
        return hold
    return _reservation_node_disk_hold(project)


def _reservation_node_disk_hold(project: str | None = None) -> dict[str, Any] | None:
    """The hold the reservation's own node imposes, or None."""
    from reckon.crew import placement

    try:
        reservation = placement.read_reservation(project)
    except (OSError, ValueError):
        return None
    return placement.reservation_node_disk_hold(reservation)


def _fleet_node_disk_hold() -> dict[str, Any] | None:
    """Read the target fleet disk locally or through its published sample."""
    import json
    import socket

    from reckon.crew import fleet_supervisor as supervisor

    try:
        fleet = json.loads(
            (supervisor.state_directory() / supervisor.RECORD_NAME).read_text()
        )
    except (OSError, ValueError):
        return None
    if not isinstance(fleet, dict) or not fleet.get("node"):
        return None
    if str(fleet["node"]).split(".")[0] != socket.gethostname().split(".")[0]:
        try:
            sample = supervisor.published_node_disk_sample()
        except supervisor.NodeDiskSampleError as exc:
            return supervisor.node_disk_reading_obligation(exc)
        if sample is None:
            return supervisor.node_disk_reading_obligation(
                supervisor.NodeDiskSampleError(
                    "unreadable",
                    f"Fleet node {fleet['node']} has no current published disk reading",
                )
            )
        return supervisor.node_disk_pressure(sample)
    mount = Path(os.environ.get(supervisor.NODE_DISK_ROOT_ENV) or "/tmp")  # noqa: S108 - node-local
    try:
        sample = supervisor.node_disk_snapshot(
            mount, reserve_bytes=supervisor.node_disk_reserve_bytes()
        )
    except OSError as exc:
        return {
            "kind": "node-disk-unreadable",
            "run_id": "",
            "age_seconds": 0,
            "reason": f"Fleet local disk {mount} cannot be read: {exc}",
            "next_command": "Restore the fleet local disk reading before admitting launches",
        }
    return supervisor.node_disk_pressure(sample)


#: The reads a pass makes while it releases waiters and resolves holds, each
#: named as the receipt reports it: the module that performs the read, the
#: callable there, and the label a reader of the receipt recognises. A reader
#: not named here is not measured, so this table is the receipt's vocabulary
#: rather than a list of every call the stages make.
_READ_SOURCES: tuple[tuple[str, str, str], ...] = (
    ("reckon.crew.runs", "list_live", "live pointers"),
    ("reckon.crew.runs", "read_pointer", "run pointers"),
    ("reckon.crew.runs", "_mutate_pointer", "pointer writes"),
    (
        "reckon.crew.runs",
        "_mounted_project_roots_and_failure",
        "mount registry",
    ),
    ("reckon.crew.admission.wait_refs", "derive_wait_refs", "plan wait refs"),
    ("reckon.crew.admission.readiness", "_readiness_rows", "readiness rows"),
    ("reckon.crew.plan_review", "section_readiness_rows", "plan readiness"),
    ("reckon.crew.plan_review", "_readiness_inventory", "plan inventory"),
    ("reckon.crew.promotion", "discard_recorded", "discard records"),
    ("reckon.crew.admission.release", "_dead_sections", "live pointer scan"),
    ("reckon.crew.admission.release", "_live_runs_on", "live runs a wait names"),
    ("reckon.crew.admission.readiness", "section_hold", "section holds"),
    ("reckon.crew.admission.holds", "_session_allowance_read", "session allowance"),
    ("reckon.crew.admission.holds", "_record_pass_hold", "hold records"),
    ("reckon.crew.admission.launching", "_node_from_pointer", "request definitions"),
    ("reckon.crew.admission.wait_refs", "section_waits_for", "request waits"),
    ("reckon.crew.admission.wait_refs", "wait_projects_for", "wait projects"),
    ("reckon.crew.open_run_index", "review_paths", "review paths"),
    ("reckon.crew.admission.verdicts", "_record_readiness_verdicts", "readiness scan"),
    ("reckon.crew.admission.reviews", "_release_plan_review_holds", "review-hold scan"),
    ("reckon.crew.admission.release", "_rederive_waits", "request wait rewrite"),
    ("reckon.crew.lost_sessions", "session_lost", "lost-session reads"),
)


class _ReadTally:
    """The reads one stage made, each with how many and how long.

    A stage is measured as a whole, so an entry's seconds are the read's own: a
    read performed inside another leaves its time to the outer read and adds
    only its count, and the named times then sum to the time the stage spent
    reading rather than counting a nested read twice. Only the thread that
    opened the tally is measured, because the landing thread shares these
    readers and its reads belong to the landing.

    The readers are replaced on their own modules for the stage's duration and
    restored afterwards, so a measurement costs nothing outside its stage and a
    reader missing from the receipt is one the stage never called.
    """

    def __init__(self) -> None:
        self._thread = threading.get_ident()
        self._entries: dict[str, dict[str, Any]] = {}
        self._children: list[float] = []
        self._patched: list[tuple[Any, str, Any]] = []

    @contextmanager
    def reading(self, label: str):
        """Measure one read of ``label``, or pass through when it is not ours."""
        if threading.get_ident() != self._thread:
            yield
            return
        started = time.monotonic()
        self._children.append(0.0)
        try:
            yield
        finally:
            spent = time.monotonic() - started
            nested = self._children.pop()
            if self._children:
                self._children[-1] += spent
            entry = self._entries.setdefault(
                label, {"read": label, "count": 0, "seconds": 0.0}
            )
            entry["count"] = int(entry["count"]) + 1
            entry["seconds"] = float(entry["seconds"]) + max(0.0, spent - nested)

    def entries(self) -> list[dict[str, Any]]:
        """Each named read, heaviest first, so the largest read is the first row."""
        return [
            {
                "read": str(entry["read"]),
                "count": int(entry["count"]),
                "seconds": round(float(entry["seconds"]), 3),
            }
            for entry in sorted(
                self._entries.values(), key=lambda row: -float(row["seconds"])
            )
        ]


@contextmanager
def _read_tally():
    """Measure every named read made inside the block, then restore them.

    A stage wraps its own body in this, so the entries are that stage's reads
    and no other stage's; the readers are put back however the body ends.
    """
    import functools
    import importlib

    tally = _ReadTally()
    try:
        for module_name, attribute, label in _READ_SOURCES:
            module = importlib.import_module(module_name)
            original = getattr(module, attribute, None)
            if not callable(original):
                continue

            def timed(
                *arguments: Any,
                __original: Any = original,
                __label: str = label,
                **keywords: Any,
            ) -> Any:
                with tally.reading(__label):
                    return __original(*arguments, **keywords)

            # ``original`` and ``label`` are captured at definition, so each wrapper
            # measures the reader it names rather than whichever the loop holds last.
            functools.update_wrapper(timed, original)
            setattr(module, attribute, timed)
            tally._patched.append((module, attribute, original))
        yield tally
    finally:
        for module, attribute, original in tally._patched:
            setattr(module, attribute, original)
        tally._patched.clear()


def _record_stage_reads(result: dict[str, Any], stage: str, tally: _ReadTally) -> None:
    """Attach one stage's reads to the pass result.

    The receipt reports a stage by its seconds; the entries here say what those
    seconds were spent reading, so a pass that took 80 s can name the reads that
    took it rather than only how long it took.
    """
    reads = result.get("reads")
    if not isinstance(reads, dict):
        reads = {}
        result["reads"] = reads
    reads[stage] = tally.entries()


def admit_read_sources() -> list[tuple[str, tuple[str, ...]]]:
    """The stores a pass reads, ordered so a narrow path wins over its parent.

    The pointer directory sits inside the crew home, and the run store's
    database sits beside it, so a rule that named only the crew home would
    charge every pointer and the database to one source and name neither.

    The review store is sharded one directory per project — ``reviews/<project>``
    with thousands of records in a project's shard — so its rule names the
    store's root and the prefix match carries every shard beneath it.
    """
    from reckon import _store

    crew_home = str(runs.crew_home())
    live = str(runs.live_dir())
    review_store = str(Path(crew_home) / "reviews")
    state = str(_store._state_root())
    return [
        # The run store is SQLite; its reads never pass through ``open`` and are
        # charged to the unattributed remainder rather than to a source they
        # did not come from.
        ("run store", (str(Path(crew_home) / "run_store"),)),
        ("live and queued pointers", (live + "/",)),
        ("review store", (review_store + "/", str(Path(state) / "reviews") + "/")),
        ("ledger", (state + "/",)),
        ("plan documents", ("*/docs/plans/",)),
    ]


def _reads_by_source(
    account: Any, before: int | None, after: int | None
) -> dict[str, Any]:
    """A pass's bytes per source, with the whole-process figure beside them.

    ``process_bytes`` is what the process read during the pass, taken from its
    own ``/proc`` record; ``attributed_bytes`` is what the accounting placed.
    Their gap is named rather than hidden: a reader comparing the two sees a
    source the accounting missed, which is exactly the case the negative
    control exercises.
    """
    summary = account.summary()
    total = (
        None if before is None or after is None else max(0, int(after) - int(before))
    )
    summary["process_bytes"] = total
    if total is not None:
        summary["unattributed_bytes"] = max(
            0, total - int(summary.get("attributed_bytes") or 0)
        )
    return summary


def _record_stage_timings(
    result: dict[str, Any],
    *,
    started_at: str,
    started: float,
    released: float,
    ended: float,
    landing: Mapping[str, Any],
) -> None:
    """Record the pass's start, end and per-stage seconds on its verdict row.

    Release, waits, launch and land are measured apart because they are held by
    different things — a lane slot, a plan's wait resolution and review holds, a
    merge, a suite — and a row that reported one duration would not tell a
    reader which of them stalled. The pass reports the wait stage from its own
    clock, so no time.sleep or plan read there is charged to ``launch_seconds``,
    which then covers only launch decisions and launches. ``land_seconds`` is
    the duration of the landing action the row reports: the pass itself never
    waits for it.
    """
    result["started_at"] = started_at
    result["ended_at"] = _utc_now()
    result["release_seconds"] = round(released - started, 3)
    waits = float(result.get("waits_seconds") or 0.0)
    result["launch_seconds"] = round(max(0.0, ended - released - waits), 3)
    result["land_seconds"] = round(float(landing.get("seconds") or 0.0), 3)


def admit_until_stopped(
    *,
    lane: str = "",
    interval: float = DEFAULT_ADMIT_INTERVAL_SECONDS,
    once: bool = False,
    launcher: Callable[..., int] | None = None,
    config_for: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    lander: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Repeat the admission pass on a cadence until stopped.

    ``--once`` runs a single pass and returns, which is what a test drives. The
    loop otherwise catches ``KeyboardInterrupt`` so a stopped service returns
    the count of passes it ran rather than a traceback.

    The landing pass is not a stage of this loop: it runs in a worker thread
    under a lock that admits at most one action at a time, so a slow landing
    delays only the next landing and never a launch or a release. ``--once``
    waits for the landing pass it starts, because a manual pass reports what
    it did. That pass submits scheduler measurements without waiting for their
    jobs; their persisted identities are adopted by a later pass.

    Every pass leaves one JSON line in the verdict log under the crew home,
    including a pass over a lane with nothing queued, so a request that waited
    without launching can be read afterwards rather than inferred from a
    pointer that may since have been discarded, and an idle service is visible
    as a run of readings rather than as silence. Each reading carries the
    memory the service holds, read after the pass has handed its freed pages
    back, so a service that runs for days is measured by its own record.

    The loop also prints that same line to stdout as it is recorded, so a
    coordinator watching the bare verb sees what each pass decided while it is
    running rather than having to read the log afterwards to learn whether it
    was working. ``--once`` returns its pass to the caller instead and prints
    nothing here, because the verb reports that pass itself.

    The shared reload window observes the checkout at the head of each pass.
    Code changes coalesce until its deadline and until this image has finished
    and published a pass. An immediate request bypasses the deadline, while
    the trust check and the drain still protect every replacement.

    A replacement ends every thread this process started, so a stamp that has
    moved no longer re-executes at once: the loop starts no further promotion or
    landing, waits for those in flight to finish on their own threads, and then
    replaces the image. Waiting inside the pass is what bounds the reload, since
    the supervisor's pass bound is measured from the pass's own start.
    """
    # A service that replaced its own image in place still owns the children
    # the old image left. Registering them here, once, lets the shared reaper
    # collect them; nothing in this image refers to them otherwise.
    from reckon import file_memo
    from reckon.crew.dispatch_launch import _adopt_launched_workers_from_reexec
    from reckon.crew.fleet_supervisor import service_pass
    from reckon.crew.follower_reload import ReloadWindow
    from reckon.crew.promotion_requests import PromotionService, service_width

    _adopt_launched_workers_from_reexec()
    # The window owns the decision to drain; a moved stamp alone keeps work flowing.
    # The width is read on every pass, so a changed configuration applies at the same
    # service instance's next pass instead of waiting for an unrelated reload.
    promotions = PromotionService(width_source=service_width)
    admission_options: dict[str, Any] = {"lane": lane}
    if launcher is not None:
        admission_options["launcher"] = launcher
    if config_for is not None:
        admission_options["config_for"] = config_for
    if once:
        stamp = _admit_code_stamp()
        worker = _landing._LandingWorker(lander)

        # The release stage runs before the landing and the launch pass, on a
        # clock of its own: a section that has already landed releases its
        # waiters whether or not this pass goes on to launch or land anything.
        # A manual pass reports the landing it started, so it waits for it; the
        # service loop below does not.
        started_at = _utc_now()
        # The tally is opened before the stage's clock starts, so the cost of
        # measuring the stage is not charged to the stage.
        before_reads = file_memo.read_character_count()
        with (
            file_memo.attributing(admit_read_sources()) as read_account,
            _release.shared_pass_reads(),
        ):
            with _read_tally() as release_reads:
                started = time.monotonic()
                release = _release._release_tick()
                released = time.monotonic()
            worker.tick()
            promotions.tick()
            landing = worker.settle()
            with runs.resolution_scope():
                result = _selection.admit_once(**admission_options)
        after_reads = file_memo.read_character_count()
        result["reads_by_source"] = _reads_by_source(
            read_account, before_reads, after_reads
        )
        ended = time.monotonic()
        result["release"] = release
        result["landing"] = landing
        _record_stage_reads(result, "release", release_reads)
        _record_stage_timings(
            result,
            started_at=started_at,
            started=started,
            released=released,
            ended=ended,
            landing=landing,
        )
        result["landings_in_flight"] = _landings_in_flight(promotions, worker)
        _close_pass_memory(result)
        _verdicts._record_pass_verdicts(result, lane=lane, code_stamp=stamp)
        return result
    passes = 0
    from reckon import checkout_trust

    code_stamp = (
        checkout_trust.running_code_identity(_source_root() / "reckon")
        if checkout_trust.published_reload_image(_source_root())
        else _admit_code_stamp()
    )
    service_name = Path(
        os.environ.get("RECKON_SERVICE_PASS_PATH", "admission.pass")
    ).stem
    reload_window = ReloadWindow(service_name, code_stamp)
    worker = _landing._LandingWorker(lander)
    # The queue refills itself between passes.
    promotions.start_refill()
    # A delivered run owes a review before it can land, and its coordinator may
    # not be there to dispatch it, so the service dispatches owed reviews on a
    # clock of its own.
    from .review_sweep import ReviewSweep

    reviews = ReviewSweep()
    reviews.start()
    try:
        while True:
            with service_pass():
                newest_code = _admit_code_stamp()
                if reload_window.due(newest_code) and _checkout_code_is_trusted():
                    # Replacing this image ends every thread it started, and the
                    # promotions and landings run on those threads. So no new
                    # promotion starts once the stamp has moved, and the image
                    # is replaced only when none is left running. Until then the
                    # loop keeps serving passes on this code: a landing's
                    # measurement can take longer than a pass may, and waiting
                    # for it here would stop every launch for that long.
                    promotions.begin_drain()
                    if not promotions.in_flight():
                        reviews.stop()
                        worker.settle()
                        with reload_window.replacement(newest_code):
                            _reexec_into_current_code()
                started_at = _utc_now()
                # The landing runs in its own thread under its own lock, so this
                # pass proceeds whether or not one is in flight, and the landing
                # holds only the next landing.
                before_reads = file_memo.read_character_count()
                # One pass's waits stages share their reads: the release tick
                # and selection both advance waiting requests, and each read
                # every waited plan afresh.
                with (
                    file_memo.attributing(admit_read_sources()) as read_account,
                    _release.shared_pass_reads(),
                ):
                    worker.tick()
                    promotions.tick()
                    # Opened before the stage's clock starts, so the cost of
                    # measuring the stage is not charged to the stage.
                    with _read_tally() as release_reads:
                        started = time.monotonic()
                        release = _release._release_tick()
                        released = time.monotonic()
                    with runs.resolution_scope():
                        admitted = _selection.admit_once(**admission_options)
                after_reads = file_memo.read_character_count()
                admitted["reads_by_source"] = _reads_by_source(
                    read_account, before_reads, after_reads
                )
                ended = time.monotonic()
                landing = worker.last
                admitted["release"] = release
                admitted["landing"] = landing
                _record_stage_reads(admitted, "release", release_reads)
                _record_stage_timings(
                    admitted,
                    started_at=started_at,
                    started=started,
                    released=released,
                    ended=ended,
                    landing=landing,
                )
                admitted["landings_in_flight"] = _landings_in_flight(promotions, worker)
                _close_pass_memory(admitted)
                _verdicts._publish_pass_verdicts(
                    _verdicts._record_pass_verdicts(
                        admitted, lane=lane, code_stamp=code_stamp
                    )
                )
                reload_window.exported()
                passes += 1
            _pause(interval)
    except KeyboardInterrupt:
        return {"passes": passes}
    finally:
        promotions.stop_refill()
        reviews.stop(timeout=5.0)
        worker.stop()
