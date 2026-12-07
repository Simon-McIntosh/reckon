"""Choose and admit the requests each lane and session can launch."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence

from reckon.crew.open_run_index import operational_read

from .. import lost_sessions as _lost_sessions
from .. import queue_order
from . import holds as _holds
from . import launching as _launching
from . import ordering as _ordering
from . import queueing as _queueing
from . import readiness as _readiness
from . import release as _release
from . import reviews as _reviews
from . import service as _service
from . import verdicts as _verdicts
from .shared import (
    _LANE_GATE_WAITING_STATES,
    HOLD_VERDICTS,
    LAUNCH_FAILED_PHASE,
    QUEUED_PHASE,
    TERMINAL_VERDICTS,
    Any,
    Callable,
    CrewError,
    Mapping,
    Path,
    _dispatch_fleet_gate,
    datetime,
    nullcontext,
    runs,
    time,
)


@operational_read
def admit_once(
    *,
    launcher: Callable[..., int] | None = None,
    config_for: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    lane: str = "",
    run_id: str = "",
    now: datetime | None = None,
    lock: bool = True,
    budget_seconds: float | None = None,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Run one admission pass and report what it launched, held and failed.

    The pass reads the fleet gate, then the queued and live pointers. It ranks
    the queued entries by current lane occupancy, reserves the slots its session
    is granted, and launches independent requests concurrently. A held or paused gate launches nothing.
    A queued pointer whose arrival time cannot be read is left out of the
    ordering and named in a verdict, so it costs its own place rather than
    ending the pass for every other request on the lane.
    ``lock`` serialises the pass against a concurrent drainer so one queued run
    launches once; a caller already holding the admit lock passes ``lock=False``.
    ``run_id`` selects one queued request under that lock, skipping queue-wide
    release and recovery. Other pointers supply occupancy and claims only.
    ``budget_seconds`` bounds scheduling further launches; every started launch
    settles before the pass ends. It defaults to the flight config's
    ``admission.pass_budget_seconds``.
    ``clock`` is the monotonic clock the budget and each launch's duration are
    measured on, defaulting to :func:`time.monotonic`.
    """
    tick = clock if clock is not None else time.monotonic
    moment = now or _service._now()
    gate = _dispatch_fleet_gate()
    result: dict[str, Any] = {
        "gate": gate.get("state"),
        "launched": [],
        "held": [],
        "failed": [],
        "requeued": [],
        "verdicts": [],
        "routed": [],
        "moved": [],
        "retired": [],
        "obligations": [],
    }
    local_gated = gate.get("state") in _LANE_GATE_WAITING_STATES
    if local_gated and not run_id:
        _verdicts._record_gated_verdicts(
            result, gate=gate, lane=lane, config_for=config_for
        )
    from reckon.crew.plan_review import review_read_pass

    with (
        _service._admit_lock() if lock else nullcontext(),
        _readiness.readiness_pass(),
        review_read_pass(),
        _reviews.plan_review_pass(),
    ):
        from . import interrupted

        result["recovered"] = interrupted.recover()
        if run_id:
            selected = runs.read_pointer(run_id)
            if selected.get("phase") != QUEUED_PHASE:
                raise CrewError(
                    f"run {run_id!r} is {selected.get('phase')!r}; "
                    "named admission requires a queued request"
                )
            live = runs.list_live()
            queued = [selected]
        else:
            result["requeued"] = _launching._requeue_admitted_failures(
                runs.list_live(phase=LAUNCH_FAILED_PHASE),
                config_for=config_for,
                verdicts=result["verdicts"],
            )
            live = runs.list_live()
            # A launch past its bound holds a claim no worker backs. Releasing it
            # here, before anything is ordered, keeps the lanes and the review
            # reflex from reading a stranded span as work in flight; the released
            # run is re-read so it costs no place in the ordering this pass.
            result["released_stranded"] = _launching._release_stranded_launches(
                live, verdicts=result["verdicts"]
            )
            if result["released_stranded"]:
                live = runs.list_live()
            # The queue refills here, before anything is ordered, so a request
            # fills and drains in one pass and a lane a coordinator left empty
            # is not seen empty by the ordering that follows. A project whose
            # configuration turns this off is skipped by the stage itself.
            with _service._read_tally() as queue_reads:
                started = time.monotonic()
                # The stage resolves each project's own configuration: the pass
                # config callable below answers a request pointer, not a project.
                result["plan_queue"] = _queueing.fill_queue()
                result["queue_seconds"] = round(time.monotonic() - started, 3)
            _service._record_stage_reads(result, "plan queue", queue_reads)
            refilled = int((result.get("plan_queue") or {}).get("queued") or 0)
            if refilled:
                live = runs.list_live()
            # Readiness is re-read here, on every pass: a request waiting on its
            # section's refs moves to ``queued`` the moment the last ref lands and
            # to ``blocked-upstream`` the moment one is closed as abandoned or
            # failed, with no coordinator turn in between. This is what lets a
            # batch queued in one call launch in dependency order.
            # Opened before the stage's clock starts, so the cost of measuring
            # the stage is not charged to the stage.
            with _service._read_tally() as wait_reads:
                waits_started = time.monotonic()
                upstream = _release.advance_waiting_requests(live)
                _verdicts._record_readiness_verdicts(
                    result, live=live, lane=lane, config_for=config_for
                )
                from ..lead_decisions import release_withdrawn_holds

                result["released_plan_review"] = _reviews._release_plan_review_holds(
                    live, config_for=config_for
                )
                try:
                    result["released_withdrawn"] = release_withdrawn_holds(live)
                except (OSError, ValueError):
                    # One unreadable decision record cannot end the pass: the
                    # requests it holds keep their hold until it reads again.
                    result["released_withdrawn"] = []
                result["waits_seconds"] = round(time.monotonic() - waits_started, 3)
            _service._record_stage_reads(result, "wait", wait_reads)
            result["promoted_upstream"] = upstream["promoted"]
            result["blocked_upstream"] = upstream["blocked"]
            result["retired"] = list(upstream.get("retired") or ())
            result["upstream_obligations"] = upstream["obligations"]
            queued = [
                pointer for pointer in live if pointer.get("phase") == QUEUED_PHASE
            ]
        # Whether each session this pass lists is lost, read once per session,
        # from the pointers the pass already holds. A session's answer is what
        # retires its reviews and raises its implement work; deriving it here,
        # once, keeps that from becoming one derivation per pointer. The tally
        # makes the pass's receipt carry the bound rather than leave it to a
        # caller to measure from outside.
        with _service._read_tally() as lost_tally:
            lost_reads = _lost_sessions.LostSessionReads(pointers=live, now=moment)
            result["lost_sessions"] = lost_reads.answers(
                [
                    (
                        str(pointer.get("project") or ""),
                        str(pointer.get("session") or ""),
                    )
                    for pointer in live
                    if str(pointer.get("session") or "")
                ]
            )
        _service._record_stage_reads(result, "lost sessions", lost_tally)
        # A review request of a session nothing has heard for the threshold is
        # retired here, before any ordering or lane question, so no pass ever
        # attempts a launch for it. It is retired on this pass rather than held
        # because no lane state, and no later answer, can make it admissible: the
        # session that would read the review is gone. The pass re-reads its live
        # pointers afterwards so a retired request costs no place in the ordering.
        # A named admission decides only the request it was handed, so the
        # retirement ranges over that one request and never the whole fleet: the
        # caller's contract is that unrelated requests are left untouched, and a
        # fleet-wide scope here would retire a stranger's review on a pass that
        # was asked about one run.
        retire_scope = [selected] if run_id else live
        retired, refused = _holds._retire_lost_session_reviews(
            retire_scope, lost_reads=lost_reads, moment=moment, result=result
        )
        result["retired_lost_session"] = retired
        result["retirement_refused"] = refused
        if retired or refused:
            # Re-read without widening the pass: a named admission stays with
            # its one request, which is gone from the queue once retired. A
            # request whose discard refused is still queued but is left out of
            # this pass too -- the retirement exists to stop it launching, and
            # a refused discard does not make the session any less lost.
            live = runs.list_live()
            if run_id:
                queued = [
                    pointer
                    for pointer in live
                    if pointer.get("run_id") == run_id
                    and pointer.get("phase") == QUEUED_PHASE
                ]
            else:
                queued = [
                    pointer for pointer in live if pointer.get("phase") == QUEUED_PHASE
                ]
            if refused:
                queued = [
                    pointer
                    for pointer in queued
                    if str(pointer.get("run_id") or "") not in refused
                ]
        # Lost implement work is adopted by its plan's live coordinator or set
        # aside without stopping other deliveries from the same session.
        with _service._read_tally() as lost_work_tally:
            from .. import lost_session_work as _lost_work

            raised = _lost_work.raise_lost_session_work(
                live,
                answers=result.get("lost_sessions") or [],
                moment=moment,
            )
            result["lost_session_decision"] = raised
            result["verdicts"].extend(
                {
                    **error,
                    "allowance": None,
                    "allowance_source": "lost-session",
                    "verdict": "lost-session-decision-failed",
                }
                for error in raised.get("errors") or ()
            )
            if raised.get("retired") or raised.get("adopted"):
                live = runs.list_live()
                queued = [
                    pointer
                    for pointer in live
                    if pointer.get("phase") == QUEUED_PHASE
                    and (not run_id or pointer.get("run_id") == run_id)
                ]
            queued, suppressed = _lost_work.suppress_lost_session_requests(
                queued, sessions=raised.get("sessions") or ()
            )
            result["held_by_lost_session_decision"] = suppressed
        _service._record_stage_reads(result, "lost-session work", lost_work_tally)
        if lane:

            def included(pointer: Mapping[str, Any]) -> bool:
                backend = str(pointer.get("backend") or "")
                if backend == lane:
                    return True
                config = (
                    config_for(pointer)
                    if config_for is not None
                    else _launching._resolve_lane_config(pointer, select_local=False)
                )
                return gate_admits_request(backend, lane, config)

            excluded_by_lane = [pointer for pointer in queued if not included(pointer)]
            queued = [pointer for pointer in queued if included(pointer)]
        else:
            excluded_by_lane = []
        # A recorded answer ends the hold an answered decision put on its
        # requests. The release runs on the rows this pass holds, so a request
        # it frees is read as free in the same pass that freed it.
        from ..decision_answers import release_answered_holds

        try:
            result["released_answered"] = release_answered_holds(live)
        except (OSError, ValueError):
            # One unreadable answer cannot end the pass: the requests it held
            # keep their hold until the record reads again.
            result["released_answered"] = []
        disk_hold = _service.node_disk_admission_hold() if queued else None
        if disk_hold is not None:
            reason = str(disk_hold["reason"])
            result["obligations"].append(disk_hold)
            for pointer in queued:
                identifier = str(pointer.get("run_id") or "")
                result["held"].append(identifier)
                _holds._record_pass_hold(
                    pointer,
                    {"verdict": "held-by-gate", "reason": reason},
                    live=live,
                    moment=moment,
                )
                result["verdicts"].append(
                    _verdicts._verdict_row(
                        pointer,
                        allowance=0,
                        allowance_source="node disk reserve",
                        verdict="held-by-gate",
                        detail=reason,
                    )
                )
            result["action"] = "gated"
            return result
        if local_gated and run_id and queued:
            pointer = queued[0]
            config = (
                config_for(pointer)
                if config_for is not None
                else _launching._resolve_lane_config(pointer, select_local=False)
            )
            if str(pointer.get("backend") or "") == str(
                config.get("local_backend") or ""
            ):
                result["held"].append(run_id)
                result["verdicts"].append(
                    _verdicts._verdict_row(
                        pointer,
                        allowance=None,
                        allowance_source="fleet gate",
                        verdict="held-by-gate",
                        detail=str(gate.get("detail") or gate.get("state")),
                    )
                )
                result["action"] = "gated"
                return result
        if local_gated:
            queued = [
                pointer
                for pointer in queued
                if str(pointer.get("backend") or "")
                != str(
                    (
                        config_for(pointer)
                        if config_for is not None
                        else _launching._resolve_lane_config(
                            pointer, select_local=False
                        )
                    ).get("local_backend")
                    or ""
                )
            ]
        # A request this pass's lane filter leaves out is otherwise invisible:
        # no row, no hold and no attempt, so a coordinator reading the request
        # cannot tell it apart from one nothing has looked at. The attempt is
        # recorded here, naming the lane the request waits on, so a queued
        # request on any lane carries the reason no pass has launched it.
        for pointer in excluded_by_lane:
            other = str(pointer.get("backend") or "")
            record = {
                "verdict": "held-on-other-lane",
                "reason": (
                    f"the request is queued on lane {other or 'the default lane'!r} "
                    f"and this drainer serves {lane!r}, so no pass it runs will "
                    "launch it; a drainer for that lane is what admits it"
                ),
                "recorded_at": moment.isoformat(),
            }
            _holds._record_pass_hold(pointer, record, live=live, moment=moment)
            result["verdicts"].append(
                _verdicts._verdict_row(
                    pointer,
                    allowance=None,
                    allowance_source="this drainer serves another lane",
                    verdict="held-on-other-lane",
                    detail=record["reason"],
                )
            )
            result["held"].append(str(pointer.get("run_id") or ""))
            result.setdefault("hold_detail", {})[str(pointer.get("run_id") or "")] = (
                record["reason"]
            )
            result["excluded_by_lane"] = [
                *result.get("excluded_by_lane", ()),
                str(pointer.get("run_id") or ""),
            ]
        # A queued pointer whose arrival time cannot be read has no place in the
        # ordering, so it is set aside rather than ranked. Left to propagate, one
        # such record — a fixture, or a hand-edited record in the crew home —
        # would end the pass and the service with it, so no queued request on the
        # lane would launch for any session. The pointer is left out of the
        # ordering and named in a verdict instead, and every other request is
        # admitted in the order the pass would otherwise have given them.
        placeable, unplaceable = queue_order.partition_placeable(queued)
        order = (
            placeable
            if run_id
            else _ordering.fair_share_admission_order(
                placeable, live, now=moment, config_for=config_for
            )
        )
        remaining: dict[tuple[str, str], float | None] = {}
        allowance_sources: dict[tuple[str, str], str] = {}
        # The router's own verdict for each session read this pass, the sessions
        # whose full reading has already been waited on, and how many launches
        # each session has already been given from this pass's grant. All three
        # are per pass: a verdict describes the reading it came with, a session
        # is waited on once per pass however many requests it is holding, and a
        # session that has spent part of its grant is not read as full -- the
        # zero is this pass's own arithmetic, not the lane's reading.
        router_verdicts: dict[tuple[str, str], str] = {}
        room_waits: set[tuple[str, str]] = set()
        launches_by_key: dict[tuple[str, str], int] = {}
        verdicts: list[dict[str, Any]] = result["verdicts"]
        for pointer in unplaceable:
            allowance, source = _holds._session_allowance_read(
                pointer, config_for=config_for
            )
            _holds._record_pass_hold(
                pointer,
                {
                    "verdict": "unplaced",
                    "reason": "the request carries no readable queued_at, so the lane cannot place it",
                },
                live=live,
                moment=moment,
            )
            verdicts.append(
                _verdicts._verdict_row(
                    pointer,
                    allowance=allowance,
                    allowance_source=source,
                    verdict="unplaced",
                    detail="the queued pointer carries no readable queued_at",
                )
            )
        # The pass's own claim resolutions, so every overlap comparison reads a
        # request's resolved claims rather than resolving them again. A fresh
        # cache per pass means a request whose write paths or mounts change is
        # resolved afresh on the next pass.
        claims: dict[str, list[tuple[Path | None, Path]]] = {}
        # One claim disposition per live pointer per pass, and one shareable
        # file list per project, so the pre-dispatch claim check below costs a
        # path comparison rather than a git read of every live run.
        claim_dispositions: dict[str, Any] = {}
        shared_files: dict[tuple[str, str], frozenset[str]] = {}
        # One readiness cache for the whole pass, handed to every launch's
        # dispatch. A launch derives a project's roadmap to judge its waits, and
        # the next launch in the same project reads what this one already
        # derived instead of rebuilding it: admission throughput, not the lane,
        # is what caps how full the lane gets otherwise.
        readiness_cache: dict[str, Any] = _readiness.ReadinessCache()
        result["admissible_age_seconds"] = _verdicts._admissible_age_seconds(
            order, moment=moment, gated=local_gated, config_for=config_for
        )
        # How long the oldest request held on its plan's review has waited, so
        # an indefinite hold shows in the pass record itself rather than only
        # in the queue a reader has to go and find.
        result["held_on_plan_review_oldest_seconds"] = (
            _verdicts._plan_review_hold_oldest_seconds(live, moment=moment)
        )

        def record_hold(
            pointer: Mapping[str, Any], verdict: str, reason: str, **extra: Any
        ) -> None:
            _holds._record_pass_hold(
                pointer,
                {"verdict": verdict, "reason": reason, **extra},
                live=live,
                moment=moment,
            )

        # The deadline bounds starting additional launches. In-flight work is
        # settled under the pass lock; requests left by the deadline keep their
        # place for the next pass.
        budget = (
            budget_seconds
            if budget_seconds is not None
            else _launch_budget_from_flight()
        )
        deadline = tick() + budget
        budget_spent = False

        # Imported here: attempts imports launching, service and verdicts at its
        # top, and that chain loads this module, so a module-level import is a
        # cycle that leaves every fresh reckon process unable to start.
        from .attempts import LaunchBatch

        with LaunchBatch(result, remaining) as launches:
            candidates = deque(enumerate(order))
            deferred = []
            filling = True
            while candidates or deferred:
                if not candidates:
                    # Consider every session's free slots before waiting on a
                    # reservation another launch may return after a refusal.
                    candidates.extend(deferred)
                    deferred.clear()
                    filling = False
                index, pointer = candidates.popleft()
                launches.collect_ready()
                launches.wait_for_capacity()
                if tick() >= deadline:
                    budget_spent = True
                    break
                session = str(pointer["session"])
                allowance_key = (str(pointer.get("backend") or ""), session)
                if allowance_key not in remaining:
                    read, source, verdict = _holds._session_room_read(
                        pointer, config_for=config_for
                    )
                    remaining[allowance_key] = read
                    allowance_sources[allowance_key] = source
                    router_verdicts[allowance_key] = verdict
                allowance = remaining[allowance_key]
                if allowance is not None and allowance <= 0:
                    if filling:
                        # A grant that is exhausted here may be the whole of what
                        # holds this session, and it may clear before this pass
                        # ends. Every candidate held on it is deferred to the
                        # second sweep, where one bounded wait per session reads
                        # the router again; holding them here would end the pass
                        # on a reading of one instant.
                        deferred.append((index, pointer))
                        continue
                    launches.wait_for_allowance(allowance_key)
                    allowance = remaining[allowance_key]
                    if allowance is not None and allowance <= 0:
                        # Only a grant this pass has not spent is read as the
                        # lane's reading of full. A zero this pass's own launches
                        # produced is our arithmetic on a figure the lane already
                        # published, and re-reading it would grant the session a
                        # second helping of the same slots.
                        room = None
                        if not launches_by_key.get(allowance_key):
                            room = _wait_for_lane_room(
                                pointer,
                                config_for=config_for,
                                tick=tick,
                                deadline=deadline,
                                waited=room_waits,
                                key=allowance_key,
                                router_verdict=router_verdicts.get(allowance_key, ""),
                            )
                        if room is not None:
                            allowance, room_source = room
                            remaining[allowance_key] = allowance
                            allowance_sources[allowance_key] = room_source
                    if tick() >= deadline:
                        budget_spent = True
                        break
                allowance_source = allowance_sources[allowance_key]
                landed_subject = _holds._landed_review_subject(pointer, live=live)
                if landed_subject:
                    # A review whose subject landed before it launched can never be
                    # admitted, so no lane state — a congested gate included — may
                    # keep it queued. It is retired here rather than held, before
                    # any hold this pass could record for it.
                    result["retired"].append(str(pointer["run_id"]))
                    detail = _holds._retire_landed_review(
                        pointer, landed_subject, moment=moment, result=result
                    )
                    verdicts.append(
                        _verdicts._verdict_row(
                            pointer,
                            allowance=allowance,
                            allowance_source=allowance_source,
                            verdict="retired-landed-review",
                            detail=detail,
                        )
                    )
                    continue
                if allowance is not None and allowance <= 0:
                    result["held"].append(str(pointer["run_id"]))
                    record_hold(
                        pointer,
                        "held-for-allowance",
                        f"the lane's router grants session {session!r} no extra "
                        f"worker slot ({allowance_source})",
                    )
                    verdicts.append(
                        _verdicts._verdict_row(
                            pointer,
                            allowance=allowance,
                            allowance_source=allowance_source,
                            verdict="held-for-allowance",
                        )
                    )
                    continue
                gate_hold = _holds._lane_gate_hold(pointer, config_for=config_for)
                if gate_hold is not None:
                    # The gate would refuse the launch the release below feeds into,
                    # so the request is left where it is: releasing it would emit a
                    # withdrawal and a re-queue for a state that never moved. The
                    # session-allowance hold above is the same question's other half.
                    result["held"].append(str(pointer["run_id"]))
                    result.setdefault("hold_detail", {})[str(pointer["run_id"])] = (
                        gate_hold
                    )
                    record_hold(pointer, "held-by-gate", str(gate_hold))
                    verdicts.append(
                        _verdicts._verdict_row(
                            pointer,
                            allowance=allowance,
                            allowance_source=allowance_source,
                            verdict="held-by-gate",
                            detail=gate_hold,
                        )
                    )
                    continue
                login_hold = _holds._lane_login_hold(pointer)
                if login_hold is not None:
                    # The lane's stored login refused a launch, so the next one
                    # would exit before its first turn too. Hold the request with
                    # the dead login named rather than releasing it into a launch
                    # that cannot reach a model; the hold lifts by itself when the
                    # lane's credential changes and this pass records nothing.
                    result["held"].append(str(pointer["run_id"]))
                    result.setdefault("hold_detail", {})[str(pointer["run_id"])] = (
                        login_hold
                    )
                    record_hold(pointer, "held-on-dead-login", login_hold)
                    verdicts.append(
                        _verdicts._verdict_row(
                            pointer,
                            allowance=allowance,
                            allowance_source=allowance_source,
                            verdict="held-on-dead-login",
                            detail=login_hold,
                        )
                    )
                    continue
                shared_key = (
                    str(pointer.get("project") or ""),
                    str(pointer.get("repo") or ""),
                )
                if shared_key not in shared_files:
                    shared_files[shared_key] = (
                        runs._shared_write_paths(shared_key[0], Path(shared_key[1]))
                        if all(shared_key)
                        else frozenset()
                    )
                claim_detail = _holds._live_claim_detail(
                    pointer,
                    live,
                    dispositions=claim_dispositions,
                    shared_files=shared_files[shared_key],
                )
                if claim_detail is not None:
                    claim_hold = str(claim_detail["reason"])
                    # A live run's claim on a path this request writes is not cured
                    # by waiting out a back-off: the attempt could only be refused
                    # again, at the cost of a whole dispatch. The request keeps its
                    # place, and the pass admits the next candidate.
                    result["held"].append(str(pointer["run_id"]))
                    result.setdefault("hold_detail", {})[str(pointer["run_id"])] = (
                        claim_hold
                    )
                    record_hold(
                        pointer,
                        "held-on-claim",
                        claim_hold,
                        holder=claim_detail["holder"],
                    )
                    verdicts.append(
                        _verdicts._verdict_row(
                            pointer,
                            allowance=allowance,
                            allowance_source=allowance_source,
                            verdict="held-on-claim",
                            detail=claim_hold,
                        )
                    )
                    continue
                until_changed = _holds._until_changed_hold(
                    pointer, config_for=config_for
                )
                if until_changed is not None:
                    result["held"].append(str(pointer["run_id"]))
                    result.setdefault("hold_detail", {})[str(pointer["run_id"])] = (
                        until_changed
                    )
                    record_hold(pointer, "held-until-changed", str(until_changed))
                    verdicts.append(
                        _verdicts._verdict_row(
                            pointer,
                            allowance=allowance,
                            allowance_source=allowance_source,
                            verdict="held-until-changed",
                            detail=until_changed,
                        )
                    )
                    continue
                backoff_hold = _holds._retry_backoff_hold(
                    pointer, moment=moment, config_for=config_for
                )
                if backoff_hold is not None:
                    # The request failed for a reason other than a lane hold and
                    # nothing it depends on has changed yet, so it is left exactly as
                    # it is rather than released, failed and restored again.
                    result["held"].append(str(pointer["run_id"]))
                    result.setdefault("hold_detail", {})[str(pointer["run_id"])] = (
                        backoff_hold
                    )
                    record_hold(pointer, "held-on-retry-backoff", str(backoff_hold))
                    verdicts.append(
                        _verdicts._verdict_row(
                            pointer,
                            allowance=allowance,
                            allowance_source=allowance_source,
                            verdict="held-on-retry-backoff",
                            detail=backoff_hold,
                            retry_at=str(pointer.get("retry_at") or ""),
                        )
                    )
                    continue
                overlap = _holds._earlier_overlapping_request(
                    pointer,
                    order[:index],
                    moment=moment,
                    claims=claims,
                    fenced=_holds._non_binding_holds(verdicts),
                    shared=shared_files[shared_key],
                )
                if overlap is not None:
                    # An earlier-ranked queued request names a path a merge cannot
                    # reconcile — a plan document, generated state, a cumulative
                    # evidence record, a figure directory or a dependency lock —
                    # and this one names it too, so this launch would be refused
                    # against a claim that fences nothing while both wait. Source
                    # paths are not a reason to wait: the worktrees isolate the
                    # edits and the merge reconciles them. It is left exactly as it
                    # is — queued, with no failure recorded — and the head of the
                    # queue, which has no earlier overlap, is never held this way.
                    # An earlier request the pass has already held is not a fence:
                    # it cannot launch, so holding this one behind it would stop
                    # the lane on a request that is waiting elsewhere.
                    result["held"].append(str(pointer["run_id"]))
                    result.setdefault("hold_detail", {})[str(pointer["run_id"])] = (
                        f"held behind earlier queued request "
                        f"{str(overlap.get('run_id') or 'unknown')!r} over a shared path"
                    )
                    record_hold(
                        pointer,
                        "held-behind-earlier-request",
                        f"an earlier ranked request "
                        f"{str(overlap.get('run_id') or 'unknown')!r} names a write "
                        "path this request also names, so it goes first",
                    )
                    verdicts.append(
                        _verdicts._verdict_row(
                            pointer,
                            allowance=allowance,
                            allowance_source=allowance_source,
                            verdict="held-behind-earlier-request",
                            detail=str(overlap.get("run_id") or ""),
                        )
                    )
                    continue
                review_owed = _reviews._plan_review_owed(pointer, config_for=config_for)
                if review_owed is not None and _reviews._hold_for_plan_review(
                    pointer, review_owed
                ):
                    # The plan's own units moved under the request since it was
                    # queued. Held, not failed: the request keeps its place, its
                    # waits and its stored brief, and the pass that finds a stored
                    # review covering those units releases it without a
                    # coordinator turn.
                    result["held"].append(str(pointer["run_id"]))
                    result.setdefault("hold_detail", {})[str(pointer["run_id"])] = (
                        review_owed
                    )
                    record_hold(pointer, "held-on-plan-review", str(review_owed))
                    verdicts.append(
                        _verdicts._verdict_row(
                            pointer,
                            allowance=allowance,
                            allowance_source=allowance_source,
                            verdict="held-on-plan-review",
                            detail=review_owed,
                        )
                    )
                    continue
                reread_refusal = _launching._launch_reread_refusal(pointer)
                if reread_refusal:
                    # The request moved after this pass read it as queued, so it is
                    # left exactly as it now stands rather than launched from a
                    # reading that has gone stale. Its wait is not a slot hold, so
                    # the stall record names it for a coordinator instead.
                    verdicts.append(
                        _verdicts._verdict_row(
                            pointer,
                            allowance=allowance,
                            allowance_source=allowance_source,
                            verdict="refused-before-launch",
                            detail=reread_refusal,
                        )
                    )
                    continue
                launches_by_key[allowance_key] = (
                    launches_by_key.get(allowance_key, 0) + 1
                )
                launches.submit(
                    allowance_key,
                    pointer,
                    allowance=allowance,
                    allowance_source=allowance_source,
                    launcher=launcher,
                    config_for=config_for,
                    readiness_cache=readiness_cache,
                    live=live,
                    moment=moment,
                    lane=lane,
                    tick=tick,
                )
        ranks = {str(pointer["run_id"]): index for index, pointer in enumerate(order)}
        result["launched"].sort(key=lambda identity: ranks.get(identity, len(order)))
        verdicts.sort(key=lambda row: ranks.get(str(row["run_id"]), len(order)))
        # A service-filed request held on its plan's review waits on a review
        # no session owns, so the service composes it. The stage reads this
        # pass's own listing, holds written by the loop above included, and
        # leaves a plan a live session coordinates to that session.
        from . import review_compose as _review_compose

        result["composed_unowned_reviews"] = (
            _review_compose.compose_unowned_plan_reviews(
                live,
                config_for=config_for,
                launcher=launcher,
            )
        )
        # A review that is stored and still holds findings has nobody to answer
        # them on a plan no session coordinates, so the service dispatches the
        # one run that answers them. A plan whose reviews keep coming back with
        # a finding open goes to the lead instead of a further run.
        from . import answer_compose as _answer_compose

        result["answered_unowned_findings"] = (
            _answer_compose.answer_unowned_plan_findings(
                live,
                config_for=config_for,
                launcher=launcher,
            )
        )
        result["launch_budget_seconds"] = budget
        result["launch_budget_exhausted"] = budget_spent
        # What each role got from this pass and the oldest it left waiting, so a
        # reader can see whether a backlog is draining or the other role is
        # taking the seats it needs.
        result["role_cadence"] = _ordering.role_cadence(
            order, launched=result["launched"], now=moment
        )
        # The queue's own liveness, recorded after the pass has decided what to
        # do with each request: a request this pass held on purpose is not
        # stalled, because the hold names the reason it waits. What remains is a
        # request the lane could have advanced and did not.
        held_this_pass = {
            str(row.get("run_id") or "")
            for row in result["verdicts"]
            if str(row.get("verdict") or "") in HOLD_VERDICTS | TERMINAL_VERDICTS
        }
        held_this_pass.update(result.get("restore_failure_detail", {}))
        result["stalls"] = _verdicts._record_stalls(
            order,
            moment=moment,
            gated=local_gated,
            live=live,
            config_for=config_for,
            claim_dispositions=claim_dispositions,
            shared_files=shared_files,
            held=held_this_pass,
            result=result,
        )
        result["action"] = (
            "admitted" if result["launched"] else "gated" if local_gated else "idle"
        )
        # Every row a pass records carries the queue's age beside its own
        # verdict, so a row that says a request was held also says how old the
        # queue it was held in was. The figure is the pass's, not the row's, and
        # is set here once rather than threaded through every verdict site.
        admissible_age = result.get("admissible_age_seconds")
        for row in result["verdicts"]:
            row.setdefault("admissible_age_seconds", admissible_age)
        _name_set_aside_claims(
            order,
            verdicts,
            live=live,
            dispositions=claim_dispositions,
            shared_files=shared_files,
        )
        if not local_gated:
            _record_admission_positions(
                order, verdicts, moment=moment, ordered=not bool(run_id)
            )
        return result


def _name_set_aside_claims(
    order: Sequence[Mapping[str, Any]],
    verdicts: list[dict[str, Any]],
    *,
    live: Sequence[Mapping[str, Any]],
    dispositions: dict[str, Any],
    shared_files: dict[tuple[str, str], frozenset[str]],
) -> None:
    """Name on each launched row the lapsed claims the request walked past.

    A delivered run whose session ended and whose records went quiet stops
    fencing its paths, and the request it fenced launches. The row would
    otherwise read as though nothing had ever held it, which is the record a
    coordinator cannot use to find the run that is still owed a landing. The
    note is written for launched rows only: a row that says the request waited
    already carries the reason.
    """
    by_run = {str(pointer.get("run_id") or ""): pointer for pointer in order}
    for row in verdicts:
        if str(row.get("verdict") or "") != "launched":
            continue
        pointer = by_run.get(str(row.get("run_id") or ""))
        if pointer is None:
            continue
        shared_key = (
            str(pointer.get("project") or ""),
            str(pointer.get("repo") or ""),
        )
        details = _holds._set_aside_claim_details(
            pointer,
            live,
            dispositions=dispositions,
            shared_files=shared_files.get(shared_key, frozenset()),
        )
        if not details:
            continue
        row["set_aside"] = details
        note = "; ".join(str(item.get("reason") or "") for item in details)
        row["detail"] = f"{row['detail']} — {note}" if row.get("detail") else note


def gate_admits_request(backend: str, lane: str, config: Mapping[str, Any]) -> bool:
    """Whether a request queued under ``backend`` is served by a drainer started
    for ``lane``.

    A lane served by more than one backend is one lane: a request queued under
    any of those names is served by a drainer started for another, because the
    two publish one lane document. The gate holds on the lane, never on the
    name, so moving the configured local backend from one name to another moves
    no admission decision.
    """
    if backend == lane:
        return True
    # The drainer that serves the local lane reads the lane document, so two
    # backends publishing one document are one lane whatever they are called.
    return drainer_serves_the_local_lane(lane, config)


def drainer_serves_the_local_lane(lane: str, config: Mapping[str, Any]) -> bool:
    """Whether a drainer started for ``lane`` is the installed local drainer.

    The local drainer is the one that admits every route, and it is declared
    once, outside the flight configuration, under the name of whichever local
    backend was current when it was declared. A local lane can be reached
    through more than one backend: each is a different worker harness in front
    of the same model server, publishing one lane document. Moving the
    configured local backend from one of them to another does not move the
    lane, so a drainer named for either is still the local drainer. Compared by
    name alone it would stop admitting every request not queued under its own
    backend, and nothing would report the queue as undrained.

    So the drainer serves the local lane when its name is the configured local
    backend, or when its backend and the configured one resolve to the same
    lane. The resolution is the worker treatment's own
    (:func:`reckon.crew.worker_behaviour.lane_identity`) rather than a second
    reading of ``lane_document`` here: the drainer's decision and the lane a
    launch records must agree, so they are one answer computed once.
    """
    local = str(config.get("local_backend") or "")
    if not lane or not local:
        return False
    if lane == local:
        return True
    backends = config.get("backends")
    if not isinstance(backends, Mapping):
        return False
    from reckon.crew.worker_behaviour import lane_identity

    def document(name: str) -> str:
        settings = backends.get(name)
        return lane_identity(
            name, settings if isinstance(settings, Mapping) else None, config
        )

    served = document(lane)
    # A backend declaring no lane document resolves to its own name, which is
    # not a shared lane: only a declared document makes two names one lane.
    return served != lane and served == document(local)


# How long one pass waits for a lane that granted no worker slot to publish room
# again, and the cadence it re-reads on. A pass used to end on the reading it
# took, so a full reading held every queued request until the next pass -- 45 to
# 185 seconds on the fleet -- while the lane's own grants cleared in seconds. The
# wait is bounded because a full reading that persists is a lane that really is
# saturated, and the pass must still return to do the rest of its work.
LANE_ROOM_WAIT_SECONDS = 30.0
LANE_ROOM_POLL_SECONDS = 1.0


def _wait_for_lane_room(
    pointer: Mapping[str, Any],
    *,
    config_for: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None,
    tick: Callable[[], float],
    deadline: float,
    waited: set[tuple[str, str]],
    key: tuple[str, str],
    router_verdict: str,
) -> tuple[float | None, str] | None:
    """Wait, bounded, for a lane that granted no slot to publish room again.

    Returns the allowance the later reading published together with its source,
    or ``None`` when the lane is still full when the wait ends, the session was
    already waited on this pass, or the lane is paused. Three things keep this
    one wait per session per pass rather than a poll loop that ends with the
    pass:

    * a session already waited on this pass is not waited on again, so a queue
      of twelve requests costs one wait, not twelve;
    * the wait never outlasts the pass's own launch deadline, so a lane cannot
      hold a pass open past the budget the pass was given;
    * a paused lane is not waited on at all. A full reading is an instant that
      clears as the requests the router already holds complete, while a pause
      is the lane stating it takes no work, and a later reading of the same
      pause is not worth a wait. A re-read that comes back paused ends the wait
      for the same reason.

    The read is a fresh one. The figure this pass cached is the reading being
    waited out, so reusing it would answer the fresh question with the stale
    instant, and no wait would ever end for a lane that reopened.

    The wait pauses on the service's own pause seam, so a caller driving this
    pass with a stub pause keeps it fast without changing what the pass
    decides.
    """
    if router_verdict == "paused" or key in waited:
        return None
    seconds = min(LANE_ROOM_WAIT_SECONDS, deadline - tick())
    if seconds <= 0:
        return None
    waited.add(key)
    # The config is resolved once here rather than per read: a lane document
    # sitting on a shared filesystem is re-read every poll, while the mounts and
    # lane declarations behind the config do not move inside one wait.
    config = (
        config_for(pointer)
        if config_for is not None
        else _launching._resolve_lane_config(pointer)
    )

    def frozen(_pointer: Mapping[str, Any]) -> Mapping[str, Any]:
        return config

    for _poll in range(max(1, int(seconds // LANE_ROOM_POLL_SECONDS))):
        _service._pause(LANE_ROOM_POLL_SECONDS)
        allowance, source, verdict = _holds._session_room_read(
            pointer, config_for=frozen
        )
        if verdict == "paused":
            return None
        if allowance is None or allowance > 0:
            return allowance, source
    return None


def _launch_budget_from_flight() -> float:
    """The seconds one admission pass may spend launching, from flight.

    Read once per pass rather than per launch, so a pass's deadline is one
    figure the whole loop is charged against.
    """
    from reckon import flight

    return flight.admission_pass_budget_seconds(flight.resolve().config)


def _record_admission_positions(
    order: list[Mapping[str, Any]],
    verdicts: list[dict[str, Any]],
    *,
    moment: datetime,
    ordered: bool,
) -> None:
    """Persist this pass's order and verdict without reviving a removed pointer.

    The rank key starts with the computed position: fair-share and roadmap
    ranking have already been applied. Arrival time and identity bind that key
    to this queue snapshot without deriving a second ordering for the reader.
    A named admission makes no queue-wide order and keeps the stored position.
    An unchanged verdict keeps its receipt time, so repeatedly observing the
    same hold leaves the pointer unchanged. Holding reasons remain in the
    hold record rather than being duplicated in the attempt receipt.
    """
    by_run = {row["run_id"]: row for row in verdicts}
    for position, pointer in enumerate(order, 1):
        run_id = str(pointer["run_id"])
        verdict = by_run.get(run_id)
        if verdict is None or verdict["verdict"] == "launched":
            continue

        attempt = {key: verdict[key] for key in ("run_id", "verdict")}
        updates: dict[str, Any] = {}
        if ordered:
            updates["queue_position"] = position
            updates["rank_key"] = [position, pointer["queued_at"], run_id]

        def stamp(
            current: dict[str, Any], updates=updates, pointer=pointer
        ) -> dict[str, Any]:
            _launching._require_live_writeback(pointer)
            if current.get("phase") == QUEUED_PHASE:
                current.update(updates)
            return current

        try:
            current = runs.read_pointer(run_id)
            previous = current.get("last_admission") or {}
            same_attempt = {
                key: value for key, value in previous.items() if key != "recorded_at"
            } == attempt
            if same_attempt and all(
                current.get(key) == value for key, value in updates.items()
            ):
                continue
            updates["last_admission"] = {
                **attempt,
                "recorded_at": moment.isoformat(),
            }
            runs._mutate_pointer(run_id, stamp)
        except CrewError:
            # A promoted or discarded request no longer belongs to this pass.
            continue
        except OSError as exc:
            verdict["queue_record_error"] = str(exc)
