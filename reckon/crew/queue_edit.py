"""Steer a queued request while it is still waiting to launch.

A request that has not launched is not yet a run: its steering text, its
measure, its write scope, its time budget and its route are still the
coordinator's to change, and dropping it costs a queue entry rather than a
worker. These three operations own that window:

* :func:`edit` replaces the request's ``steering.md`` and its declared fields,
  and refuses a change that would leave the request failing the same contract
  checks a dispatch applies before any worker exists;
* :func:`reprioritise` records an explicit priority override on the request, so
  the ranking that consumes it reads the request rather than a coordinator's
  memory — and on a run that has delivered, so its review and its promotion
  move with the points the coordinator spent on it;
* :func:`drop` removes a waiting request through the same removal a discard
  performs, and refuses every phase that is not still waiting.

The launched side is deliberately not here: once a request has launched, the
worker holds the brief it read and the run's own verbs act on it. Every
operation therefore refuses a pointer whose phase is no longer waiting rather
than editing a run underneath a worker. The one exception is a delivered run's
points: its worker has ended and nothing reads its brief, while its review and
its promotion are still queued, so a raise there orders records rather than
steering a run.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping, MutableMapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reckon.crew.node import (
    CompetenceLimit,
    CrewError,
    ScopeConflict,
    TaskNode,
    validate_node,
)

#: The one file a waiting request's steering text lives in, inside the request's
#: own run directory. The queued path writes it at queue time and admission
#: reads it at launch, so an edit and a launch resolve the same file.
STEERING_FILENAME = "steering.md"

#: The phases in which a request is still waiting to launch, and so is still the
#: coordinator's to change or remove.
WAITING_PHASES: tuple[str, ...] = ("queued", "awaiting-upstream", "held")

#: The node fields an edit may replace beside the steering text.
EDITABLE_NODE_FIELDS: tuple[str, ...] = ("done_when", "write_paths", "time_budget")

#: The one target a hold may name as what the request waits on. A hold on the
#: lead's word is the only hold that must carry a decision record: its answer
#: releases the request, so the question has to outlive the session that placed
#: the hold. Every other hold is a coordinator's to release and is unchanged.
LEAD_WAIT = "lead"

#: The fields a decision record needs before a hold may cite it, in the order a
#: caller omitting several is told about them. The recorder enforces the same
#: set when the record is written; a hold re-asks it because the file on disk
#: is a plain file that can be edited after the record was made, and a hold
#: citing an incomplete record would sit behind a question the lead cannot
#: answer.
HOLD_RECORD_FIELDS: tuple[str, ...] = (
    "question",
    "context",
    "project",
    "session",
    "plan",
    "section",
    "options",
    "recommended",
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _phase_of(record: Mapping[str, Any]) -> str:
    return str(record.get("phase") or "")


def _refuse_unless_waiting(
    record: Mapping[str, Any], verb: str, *, delivered_too: bool = False
) -> None:
    """Refuse a request that is no longer waiting, naming the phase it holds.

    A pointer past these phases may have a worker reading its brief right now,
    so an edit would change a document the run has already recorded a digest of
    and a drop would remove a live run's record. Both are refused here rather
    than at a later gate that would have to repeat the distinction.

    ``delivered_too`` admits a run whose worker has delivered: a coordinator
    reprioritises one to move its review and its promotion, which are queued
    rather than running, so the verb acts on records no worker is reading. A
    running run is still refused, because the points it launched with already
    returned and a change there orders nothing.
    """
    from reckon.crew import runs as runs_module

    phase = _phase_of(record)
    allowed = WAITING_PHASES
    if delivered_too:
        allowed = (*WAITING_PHASES, *runs_module.DELIVERED_POINTER_PHASES)
    if phase in allowed:
        return
    run_id = str(record.get("run_id") or "")
    tail = (
        "only a request that has not launched, or a run that has delivered, "
        "can be changed or dropped"
        if delivered_too
        else "only a request that has not launched can be changed or dropped"
    )
    raise CrewError(
        f"cannot {verb} request {run_id!r}: it is "
        f"{phase or 'in an unrecorded phase'}, not one of "
        f"{', '.join(allowed)}; {tail}"
    )


def _read_request(run_id: str, project: str | None) -> dict[str, Any]:
    from reckon.crew import runs as runs_module

    record = runs_module.read_pointer(run_id)
    if project and str(record.get("project") or "") != str(project):
        raise CrewError(
            f"run {run_id!r} belongs to project "
            f"{str(record.get('project') or '')!r}, not {project!r}"
        )
    return record


def plan_hold_path(project: str) -> Path:
    """The file one project's plan-level holds are recorded in.

    A plan hold is steering state rather than a request, so it lives beside the
    live pointers under the crew home and is never committed. One file per
    project keeps a hold and a release of two plans from rewriting each other
    and gives a reader one stat to decide whether anything is held.
    """
    from reckon.crew import runs as runs_module

    readable = re.sub(r"[^A-Za-z0-9._-]", "-", project).strip("-") or "project"
    digest = hashlib.sha256(project.encode()).hexdigest()[:12]
    return runs_module.crew_home() / "plan_holds" / f"{readable}-{digest}.json"


def plan_holds(project: str) -> dict[str, dict[str, Any]]:
    """Every plan of one project a coordinator has held, keyed by plan slug.

    An unreadable file answers no holds rather than an error: the file is
    written atomically, so a reader that cannot parse it is looking at
    something nobody wrote, and holding work on that basis would keep a plan
    out of the queue for a reason no coordinator gave.
    """
    path = plan_hold_path(project)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {
        str(slug): record for slug, record in loaded.items() if isinstance(record, dict)
    }


def plan_hold(project: str, plan: str) -> dict[str, Any] | None:
    """The hold covering one plan, or ``None`` when nothing holds it."""
    return plan_holds(project).get(str(plan))


def _write_plan_holds(project: str, holds: Mapping[str, Any]) -> None:
    path = plan_hold_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(dict(holds), sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(temporary, path)


def hold_plan(
    project: str, plan: str, *, reason: str, session: str = ""
) -> dict[str, Any]:
    """Keep a plan's work out of the service's queue, request or none.

    A plan hold is what a coordinator uses when the plan has no request to hold
    yet: it covers every waiting request the plan already has and every request
    filed for it later, and the queue read answers it as the plan-level hold it
    is. Written under the file's own lock so two coordinators holding two plans
    of one project do not lose each other's record.
    """
    from reckon.node_exclusive_lock import exclusive_lock

    path = plan_hold_path(project)
    with exclusive_lock(path.with_suffix(".lock")):
        holds = plan_holds(project)
        record = {
            "plan": plan,
            "project": project,
            "reason": reason,
            "session": session,
            "held_at": _now(),
        }
        holds[str(plan)] = record
        _write_plan_holds(project, holds)
    return record


def release_plan(project: str, plan: str, *, reason: str = "") -> dict[str, Any] | None:
    """Remove a plan hold, returning the record it removed.

    ``None`` means the plan was not held, which a caller reports rather than
    treating as a release.
    """
    from reckon.node_exclusive_lock import exclusive_lock

    path = plan_hold_path(project)
    with exclusive_lock(path.with_suffix(".lock")):
        holds = plan_holds(project)
        removed = holds.pop(str(plan), None)
        if removed is None:
            return None
        _write_plan_holds(project, holds)
    return {**removed, "released_at": _now(), "release_reason": reason}


def steering_path(run_id: str) -> Path:
    """The steering file a waiting request's launch reads."""
    from reckon.crew import runs as runs_module

    return runs_module.run_dir(run_id) / STEERING_FILENAME


def _node_of(record: Mapping[str, Any]) -> TaskNode:
    """Rebuild the request's node, honouring the queued directory's defaults."""
    from reckon.crew.queue_admission import _node_from_pointer

    return _node_from_pointer(record)


def _backend_serves_pair(
    config: Mapping[str, Any], backend: str, lane: str, model_key: str
) -> bool:
    """Whether the named backend's own entry carries ``(lane, model_key)``.

    Two backends may serve one pair, such as a lane's plain backend and an
    editing variant of it, so the pair alone does not name the backend. The
    named backend's own entry is what decides whether it can run the model, by
    the same two paths the catalogue resolver accepts: an entry carrying the
    pair, or the lane's own backend serving one of the lane's declared models.
    """
    entry = (config.get("backends") or {}).get(backend)
    if not isinstance(entry, Mapping):
        return False
    if str(entry.get("lane") or "") != lane:
        return False
    if str(entry.get("model_key") or "") == model_key:
        return True
    declared = (config.get("lanes") or {}).get(lane) or {}
    return model_key in (declared.get("models") or {})


def _pair_a_named_backend_serves(
    config: Mapping[str, Any], backend: str, model: str
) -> tuple[str, str]:
    """The ``(lane, model key)`` a named backend serves for ``model``, or a refusal.

    A model name may be declared by more than one lane, and one lane may be
    served by more than one backend, so resolving the model on its own returns
    whichever backend the configuration happens to list first. The backend the
    edit named is asked directly instead: the model is resolved within that
    backend's own lane, and refused naming both when the lane does not declare
    it or the backend's entry does not serve the pair.
    """
    from reckon import ledger

    backends = config.get("backends") or {}
    entry = backends.get(backend)
    if not isinstance(entry, Mapping):
        defined = ", ".join(sorted(str(name) for name in backends))
        raise CrewError(
            f"backend {backend!r} is not defined by the flight configuration "
            f"(defined backends: {defined or 'none'})"
        )
    lane = str(entry.get("lane") or "") or str(ledger.resolve_name(backend)[0] or "")
    lane_filter = lane or None
    try:
        resolved_lane, model_key = ledger.resolve_name(model, lane=lane_filter)
    except ValueError as exc:
        raise CrewError(
            f"backend {backend!r} does not serve model {model!r}: {exc}"
        ) from exc
    if resolved_lane is None:
        raise CrewError(
            f"backend {backend!r} does not serve model {model!r}: "
            f"{ledger._undeclared_model_refusal(model, lane_filter)}"
        )
    if not _backend_serves_pair(config, backend, resolved_lane, str(model_key)):
        raise CrewError(
            f"backend {backend!r} does not serve model {model!r} "
            f"(lane {resolved_lane!r}, model key {model_key!r})"
        )
    return resolved_lane, str(model_key)


def _named_route(
    record: Mapping[str, Any], backend: str, model: str
) -> dict[str, str] | None:
    """Resolve an edited route through the checks a dispatch applies to ``--backend``.

    A route named here is a named route, not a hint: it passes the same
    override checks a dispatch's own lane and model do, so an edit cannot put a
    backend, a lane or a model the flight configuration does not serve on a
    request. A backend named beside a model is kept when that backend serves the
    model, because which backend runs a pair is the caller's decision; the
    backend's lane and model key are returned beside its name, so a later
    reader carries the catalogue pair without re-resolving a name that may
    since have moved.
    """
    from reckon import ledger
    from reckon.crew.queue_admission import _resolve_lane_config
    from reckon.crew_dispatch_commands import (
        _model_narrowed_backend,
        _refuse_a_combined_lane_model_backend,
    )

    if not backend and not model:
        return None
    config = _resolve_lane_config(record)
    _refuse_a_combined_lane_model_backend(backend)
    if model:
        if backend:
            lane, model_key = _pair_a_named_backend_serves(config, backend, model)
            return {
                "backend": str(backend),
                "lane": lane,
                "model_key": model_key,
            }
        try:
            backend_name, lane, model_key = _model_narrowed_backend(
                config, model, backend, local=bool(record.get("local"))
            )
        except Exception as exc:
            raise CrewError(str(getattr(exc, "message", exc))) from exc
        return {
            "backend": str(backend_name),
            "lane": str(lane),
            "model_key": str(model_key),
        }
    lane, model_key = ledger.resolve_name(backend)
    entry = (config.get("backends") or {}).get(backend)
    if entry is None and lane is None:
        defined = ", ".join(
            sorted(str(name) for name in (config.get("backends") or {}))
        )
        raise CrewError(
            f"backend {backend!r} is not defined by the flight configuration "
            f"(defined backends: {defined or 'none'})"
        )
    if isinstance(entry, Mapping):
        return {
            "backend": str(backend),
            "lane": str(entry.get("lane") or lane or ""),
            "model_key": str(entry.get("model_key") or model_key or ""),
        }
    return {
        "backend": str(backend),
        "lane": str(lane or ""),
        "model_key": str(model_key or ""),
    }


def _contract_findings(
    node: TaskNode, record: Mapping[str, Any]
) -> list[dict[str, str]]:
    """Judge the edited node against the checks a dispatch applies before a launch.

    The dispatch's own ``validate_node`` is the contract, so an edit cannot
    leave a request that the admission pass would refuse at launch. The
    decisions the original dispatch recorded as locked travel with the request,
    so an edit is judged under the same locks the launch will be.
    """
    from reckon.crew.queue_admission import _resolve_lane_config
    from reckon.crew.routing import resolve_role_override, resolved_time_ceiling

    options = record.get("dispatch_options") or {}
    config = _resolve_lane_config(record)
    node.manifest_path = str((record.get("node") or {}).get("manifest_path") or "")
    lane = str(
        record.get("backend")
        or record.get("lane")
        or config.get("local_backend")
        or config.get("default_backend")
        or ""
    )
    effective_backend = (
        resolve_role_override(config, node.role, node.spec_level, lane)[1]
        if lane
        else {}
    )
    # The execution override is a decision the request's dispatch already
    # recorded (``--allow-execution-mismatch``), so the edit judges the request
    # under it rather than refusing a request that was legitimately stored.
    verdict = validate_node(
        node,
        locked_decisions=tuple(options.get("locked_decisions") or ()),
        budget_ceiling=resolved_time_ceiling(config),
        execution_capable=effective_backend.get("execution_capable"),
        override=bool(
            options.get("execution_override")
            or options.get("allow_execution_mismatch")
            or (record.get("execution_fit") or {}).get("override")
        ),
        repository=str(record.get("repo") or "") or None,
    )
    return list(verdict.findings)


def _live_claim_conflict(
    node: TaskNode, record: Mapping[str, Any]
) -> ScopeConflict | None:
    """The first live claim the edited write scope would collide with.

    A request whose edit names a path a live run already claims would be refused
    at its next launch, and the coordinator who made the change is not there to
    read that refusal. The same comparison the admission pass makes is run here,
    while the edit can still be changed, and its answer names the holder.
    """
    from reckon.crew import runs as runs_module
    from reckon.crew.node import claim_disposition
    from reckon.crew.queue_admission import _declared_scope_paths

    here = str(record.get("run_id") or "")
    project = str(record.get("project") or "")
    repo = str(record.get("repo") or "")
    ours = _declared_scope_paths(
        {
            "run_id": here,
            "repo": repo,
            "node": {
                **(record.get("node") or {}),
                "write_paths": list(node.write_paths),
            },
        }
    )
    if not ours:
        return None
    shared = (
        runs_module._shared_write_paths(project, Path(repo))
        if project and repo
        else frozenset()
    )
    for other in runs_module.list_live(project=project or None):
        other_id = str(other.get("run_id") or "")
        if not other_id or other_id == here:
            continue
        other_repo = str(other.get("repo") or "")
        if (
            repo
            and other_repo
            and os.path.normpath(other_repo) != os.path.normpath(repo)
        ):
            continue
        theirs = _declared_scope_paths(other)
        for path in ours:
            claimed = next(
                (
                    claim
                    for claim in theirs
                    if runs_module._scopes_overlap(path, claim)
                    and not runs_module._claim_paths_share(shared, path, claim)
                ),
                None,
            )
            if claimed is None or not claim_disposition(other).binding:
                continue
            refusal = ScopeConflict(
                run_id=other_id,
                node_id=str((other.get("node") or {}).get("id") or ""),
                candidate_path=path,
                claimed_path=claimed,
            )
            exclusive = runs_module._exclusive_write_pattern(shared, path)
            if exclusive:
                refusal.args = (f"{refusal}; exclusive pattern {exclusive!r}",)
            return refusal
    return None


def _context_fit_refusal(
    node: TaskNode, record: Mapping[str, Any]
) -> CompetenceLimit | None:
    """Refuse an edit that no lane in the configuration has the window for.

    An edit may grow a request past the lane it was queued on, which the
    admission pass would route to a wider lane. Growing it past every lane's
    window is a change no pass can place, so it is refused here, naming the
    shortfall against the widest window the configuration declares.
    """
    from reckon.crew.picker.snapshot import estimated_context_tokens
    from reckon.crew.queue_admission import _resolve_lane_config

    config = _resolve_lane_config(record)
    widest: int | None = None
    for backend in (config.get("backends") or {}).values():
        if not isinstance(backend, Mapping) or backend.get("derived_from"):
            continue
        widths = [
            int(width)
            for width in (
                backend.get("usable_input_window"),
                backend.get("effective_input_window"),
            )
            if isinstance(width, int) and not isinstance(width, bool) and width > 0
        ]
        if not widths:
            # A lane that declares no ceiling is unbounded, so nothing fits
            # outside it and no edit can outgrow every lane.
            return None
        width = min(widths)
        if widest is None or width > widest:
            widest = width
    if widest is None:
        return None
    estimated = estimated_context_tokens(node, Path(str(record.get("repo") or ".")))
    if estimated <= widest:
        return None
    return CompetenceLimit(
        {
            "allowed": False,
            "reason": "context-window-exceeded",
            "estimated_tokens": estimated,
            "window_tokens": widest,
            "shortfall_tokens": estimated - widest,
        }
    )


def edit(
    run_id: str,
    *,
    steering_path_source: str = "",
    done_when: str | None = None,
    write_paths: list[str] | None = None,
    time_budget: str | None = None,
    backend: str = "",
    model: str = "",
    project: str | None = None,
) -> dict[str, Any]:
    """
    Replace a waiting request's steering text, measure, scope, budget or route.

    ``steering_path_source`` names a file whose bytes replace the request's
    ``steering.md``; the other arguments replace the node fields they name. At
    least one change is required. The edited node is judged with the dispatch's
    own contract check before anything is written, so a refused edit leaves the
    request exactly as it was.
    """
    from reckon.crew import runs as runs_module

    changes = {
        "steering": bool(steering_path_source),
        "done_when": done_when is not None,
        "write_paths": write_paths is not None,
        "time_budget": time_budget is not None,
        "route": bool(backend or model),
    }
    if not any(changes.values()):
        raise CrewError(
            "a queue edit names at least one of a steering file, done-when, "
            "write path, time budget, backend or model"
        )

    steering_text: str | None = None
    if changes["steering"]:
        source = Path(steering_path_source).expanduser()
        try:
            steering_text = source.read_text(encoding="utf-8")
        except OSError as exc:
            raise CrewError(
                f"steering file {steering_path_source!r} could not be read: {exc}"
            ) from exc
        if not steering_text.strip():
            raise CrewError(
                f"steering file {steering_path_source!r} is empty; a request's "
                "steering text is its authority and cannot be blanked"
            )

    record = _read_request(run_id, project)
    _refuse_unless_waiting(record, "edit")

    node = _node_of(record)
    if done_when is not None:
        node.done_when = done_when
    if write_paths is not None:
        node.write_paths = list(write_paths)
    if time_budget is not None:
        node.time_budget = time_budget
    if steering_text is not None:
        node.brief = steering_text
    route = _named_route(record, backend, model)

    findings = _contract_findings(node, record)
    if findings:
        detail = "; ".join(
            f"{finding.get('property')}: {finding.get('detail')}"
            for finding in findings
        )
        raise CrewError(
            f"the edited request fails its contract checks and was not stored — {detail}"
        )

    # The two refusals the admission pass would raise later, raised here while
    # the coordinator who made the edit is still present: a claim a live run
    # holds over the new scope, and a size no lane in the configuration has the
    # window for.
    conflict = _live_claim_conflict(node, record)
    if conflict is not None:
        raise conflict
    refusal = _context_fit_refusal(node, record)
    if refusal is not None:
        raise refusal

    digest = (
        hashlib.sha256(steering_text.encode("utf-8")).hexdigest()
        if steering_text is not None
        else ""
    )

    with runs_module._pointer_lock(run_id):
        current = runs_module.read_pointer(run_id)
        # The request may have launched between the read and this lock; an edit
        # that slipped in afterwards would change a brief a worker is reading.
        _refuse_unless_waiting(current, "edit")
        node_block = dict(current.get("node") or {})
        if done_when is not None:
            node_block["done_when"] = done_when
        if write_paths is not None:
            node_block["write_paths"] = list(write_paths)
        if time_budget is not None:
            node_block["time_budget"] = time_budget
        # The fence is a sizing reference, so a budget past it is recorded
        # beside the request exactly as a dispatch records it, and a budget
        # edited back within the fence drops the note. The check above
        # recomputed it on the edited node, so the request carries the note the
        # launch would.
        node_block["over_fence_note"] = node.over_fence_note
        target = steering_path(run_id)
        if steering_text is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(steering_text, encoding="utf-8")
            node_block["brief_path"] = str(target)
            node_block["brief_sha256"] = digest
        # A field this edit set is the coordinator's, not the section's, so its
        # section-derived mark is cleared here: a release after a plan change
        # re-derives the fields the section still owns and keeps this one.
        marks = dict(node_block.get("section_derived") or {})
        for name in ("done_when", "write_paths", "time_budget"):
            if changes.get(name):
                marks.pop(name, None)
        if marks:
            node_block["section_derived"] = marks
        else:
            node_block.pop("section_derived", None)
        current["node"] = node_block
        options = dict(current.get("dispatch_options") or {})
        if route is not None:
            current["backend"] = route["backend"]
            current["requested_backend"] = route["backend"]
            current["lane"] = route["lane"]
            current["model_key"] = route["model_key"]
            options["route"] = "deterministic"
            current["named_route"] = {
                **route,
                "set_at": _now(),
                "set_by": "queue-edit",
            }
        current["dispatch_options"] = options
        current["edited_at"] = _now()
        runs_module._write_json(runs_module.pointer_path(run_id), current)

    # An edit can change the section or the brief the request was queued
    # against, so the contract recorded at queue time may name content this
    # request no longer reads. Stamping it again keeps the narrowed hold an
    # edited request is admitted under, rather than falling to the dispatch
    # gate's wider one.
    from reckon.crew.queue_admission import record_review_contract

    contract_recorded = record_review_contract(current)

    return {
        "run_id": run_id,
        "phase": _phase_of(current),
        "review_contract_recorded": bool(contract_recorded),
        "changed": [name for name, changed in changes.items() if changed],
        "steering_path": str(target) if steering_text is not None else "",
        "steering_sha256": digest,
        "route": route or {},
        "done_when": str(node_block.get("done_when") or ""),
        "write_paths": list(node_block.get("write_paths") or ()),
        "time_budget": str(node_block.get("time_budget") or ""),
    }


def reprioritise(
    run_id: str, priority: int, *, reason: str = "", project: str | None = None
) -> dict[str, Any]:
    """Record an explicit priority override on a request or a delivered run.

    The override is stored on the request itself, not applied as a one-off
    reorder, so the ranking that reads the queue sees the coordinator's intent
    on every later pass. The roadmap key the request otherwise ranks by is left
    untouched beside it, so a reader can tell an overridden request from one
    sorted by its section.

    The new points are charged against the session's declared priority budget
    exactly as a submission is, so a change cannot buy a place the session could
    not have asked for at dispatch. This request's own points are excluded from
    the total, because they are the field being changed rather than a rival.

    A delivered run may be raised too, because what a coordinator wants when it
    says "promote this run" is its review and its promotion ahead of the queue.
    Its points were returned at launch, so the raise charges them here and the
    marker records that they are held: landing retires the pointer, which is
    what returns them. The review and the promotion request carry the points
    their run held when they were composed, so a raise is written onto both —
    a pointer raised with nothing in either queue reading it would move nothing.

    Two records naming one charge is charged once. Where the review for the run
    is still queued it is the record admission ranks, so the raise is charged
    there and the run's marker is cleared rather than added to it; a run whose
    review has already started, or was never composed, has no queued record to
    hold its raise, so the marker charges the run until that pointer retires.
    """
    from reckon.crew import runs as runs_module

    record = _read_request(run_id, project)
    _refuse_unless_waiting(record, "reprioritise", delivered_too=True)

    points = int(priority)
    if points < 0:
        raise CrewError(
            f"a request's priority is a whole number of points, not {points}"
        )
    with runs_module._pointer_lock(run_id):
        current = runs_module.read_pointer(run_id)
        _refuse_unless_waiting(current, "reprioritise", delivered_too=True)
        delivered = _phase_of(current) in runs_module.DELIVERED_POINTER_PHASES
        carried = _carried_review_id(current) if delivered else ""
        _charge_points(
            current, points, run_id, reason=reason, carried_review_id=carried
        )
        runs_module._write_json(runs_module.pointer_path(run_id), current)
    if delivered:
        _carry_points_to_queued_work(current, points, carried_review_id=carried)

    return {
        "run_id": run_id,
        "phase": _phase_of(current),
        "priority": points,
        "priority_override": points,
        "reason": reason,
    }


def _charge_points(
    current: MutableMapping[str, Any],
    points: int,
    run_id: str,
    *,
    reason: str,
    carried_review_id: str = "",
) -> None:
    """Write the points onto a pointer, charging the session's budget.

    The charge is the submission's, judged against the session's other held
    requests, so a change cannot buy a place the session could not have asked
    for at dispatch. This request's own points are excluded from the total,
    because they are the field being changed rather than a rival — and so is the
    review that is about to carry the same points, because the raise is one
    charge and counting both records would charge the session twice for it.

    A delivered run's points came back at launch, because the review holding them
    is the record admission ranks and one charge needs one holder. So the raise
    records that it holds them only where nothing else does: with a queued review
    carrying them the marker is cleared, and the run's own points stay as the
    record of what the coordinator asked for.
    """
    from reckon import flight as flight_module
    from reckon.crew import runs as runs_module
    from reckon.crew.queue_admission import _resolve_lane_config

    runs_module.require_priority_budget(
        str(current.get("session") or ""),
        points,
        flight_module.queue_priority_budget(_resolve_lane_config(current)),
        exclude_run_id=run_id,
        exclude_run_ids=(carried_review_id,) if carried_review_id else (),
    )
    current["priority"] = points
    current["priority_override"] = points
    current["priority_set_at"] = _now()
    current["priority_override_set_at"] = _now()
    current["priority_override_reason"] = reason
    if _phase_of(current) in runs_module.DELIVERED_POINTER_PHASES:
        if points > 0 and not carried_review_id:
            current[runs_module.PRIORITY_DELIVERED_MARK] = True
        else:
            current.pop(runs_module.PRIORITY_DELIVERED_MARK, None)


def _carried_review_id(delivered: Mapping[str, Any]) -> str:
    """The queued review composed for a delivered run, or empty.

    A review inherits the points its run held when it was composed, so a raise
    written only onto the run reaches neither admission's order nor the
    session's charge. Resolving the review once, before the charge is charged,
    is what lets the raise be charged to one record rather than to two: the
    caller excludes this id from the budget check and marks the run only where
    this id is empty.
    """
    from reckon.crew import runs as runs_module
    from reckon.crew.recovery_review_delivery import (
        _is_review_run,
        _resolved_reviewed_run_id,
    )

    run_id = str(delivered.get("run_id") or "")
    project = str(delivered.get("project") or "")
    for pointer in runs_module._list_live_records(project=project or None):
        if _phase_of(pointer) not in WAITING_PHASES or not _is_review_run(pointer):
            continue
        review_id = str(pointer.get("run_id") or "")
        if not review_id:
            continue
        if _resolved_reviewed_run_id(pointer, project) != run_id:
            continue
        return review_id
    return ""


def _carry_points_to_queued_work(
    delivered: Mapping[str, Any], points: int, *, carried_review_id: str = ""
) -> None:
    """Write a delivered run's new points onto the review and promotion queued for it.

    Both records snapshot the points their run held when they were composed, and
    both queues rank by the snapshot rather than by the run. A raise written only
    onto the run would therefore move nothing: the coordinator's intent has to
    reach the records the two queues actually read.

    The review's own id comes from ``_carried_review_id``, so the record this
    writes is the record the charge was judged against. Only records that have
    not started are rewritten: a review already running is a review the raise
    can no longer order, and a promotion already started is a promotion no order
    can move.
    """
    from reckon.crew import promotion_requests as requests_module
    from reckon.crew import runs as runs_module

    run_id = str(delivered.get("run_id") or "")
    if carried_review_id:
        with runs_module._pointer_lock(carried_review_id):
            review = runs_module.read_pointer(carried_review_id)
            if _phase_of(review) in WAITING_PHASES:
                review["priority"] = points
                review["priority_override"] = points
                review["priority_override_set_at"] = _now()
                review["priority_override_reason"] = f"follows run {run_id}"
                runs_module._write_json(
                    runs_module.pointer_path(carried_review_id), review
                )

    request = requests_module.read_promotion(run_id)
    if request.get("phase") not in requests_module.QUEUED:
        return
    carried = dict(request)
    if points:
        carried["priority_override"] = points
    else:
        carried.pop("priority_override", None)
    runs_module._write_json(requests_module._request_path(run_id), carried)


def drop(
    run_id: str,
    *,
    reason: str = "",
    project: str | None = None,
    session: str | None = None,
) -> dict[str, Any]:
    """Remove a waiting request without promoting it.

    The removal is the discard's own path, so the departure is recorded where a
    later reader looks for it and any worktree a launch left behind is released
    by the same audit. The phase check is what makes this the queue's verb: a
    pointer past the waiting phases is a run, and dropping one is a different
    decision than withdrawing a request nobody started.

    The phase is checked again by the removal itself, against the record it
    re-reads under the pointer's lock, so a request that launches between this
    call's first read and its discard is refused rather than removed.
    """
    from reckon import crew as crew_module
    from reckon.crew import removals

    record = _read_request(run_id, project)
    _refuse_unless_waiting(record, "drop")
    phase = _phase_of(record)
    result = crew_module.discard(run_id, allowed_phases=WAITING_PHASES)
    removal = removals.record_for_request(
        record, kind=removals.KIND_DROP, reason=reason, session=session
    )
    return {
        "run_id": run_id,
        "dropped_phase": phase,
        "reason": reason,
        "removal": removal,
        **result,
    }


def _selected_requests(
    run_id: str | None,
    plan: str | None,
    session: str | None,
    project: str | None,
    *,
    release: bool,
    allow_none: bool = False,
) -> list[str]:
    from reckon.crew import runs

    if sum(bool(value) for value in (run_id, plan, session)) != 1:
        raise CrewError("name exactly one of --run, --plan or --session")
    if run_id:
        _read_request(run_id, project)
        return [run_id]
    selected = [
        str(pointer["run_id"])
        for pointer in runs.list_live(project=project)
        if (
            not plan
            or str(
                pointer.get("plan")
                or (pointer.get("node") or {}).get("plan")
                or (pointer.get("dispatch_options") or {}).get("plan_slug")
                or ""
            )
            == plan
        )
        and (not session or str(pointer.get("session") or "") == session)
        and _phase_of(pointer) in (("held",) if release else WAITING_PHASES)
    ]
    if not selected and not allow_none:
        raise CrewError(f"no waiting requests found for {plan or session!r}")
    return selected


def _lead_hold_record(awaiting: str, decision: str) -> str:
    """The decision id a hold cites, or a refusal naming what a record needs.

    A hold that names the lead as what it waits on cannot be released by the
    coordinator who placed it: the lead's answer is what releases it. So the
    question and its choices are read from a recorded decision rather than from
    the hold, and a hold naming the lead without one is refused here, before
    any pointer is written. Holds naming anything else carry no record.

    The cited record is asked for every field a lead needs to answer it — the
    recorder's own rule, re-run against the file as it stands now: an options
    list shorter than two or longer than four, or a recommendation naming no
    option, is the field at fault and the refusal says which.
    """
    target = str(awaiting or "").strip()
    identifier = str(decision or "").strip()
    if target and target.lower() != LEAD_WAIT:
        raise CrewError(
            f"a hold names {target!r} as what it waits on, but the only named "
            f"hold target is {LEAD_WAIT!r}; leave it unnamed for a coordinator's "
            "own hold"
        )
    if not identifier:
        if not target:
            return ""
        raise CrewError(
            "a hold that waits on the lead carries a decision record naming "
            + ", ".join(HOLD_RECORD_FIELDS)
            + "; record it with `crew decision record --record -` and cite it "
            "with --decision, or state another reason for the hold"
        )
    from reckon.crew.lead_decisions import recorded_decision

    try:
        recorded_decision(identifier)
    except (TypeError, ValueError) as exc:
        raise CrewError(
            f"cannot hold for the lead on decision {identifier!r}: {exc}"
        ) from exc
    return identifier


def _change_hold(
    run_id: str,
    *,
    release: bool,
    reason: str,
    awaiting: str = "",
    decision: str = "",
) -> dict[str, Any]:
    from reckon._timestamps import parse_utc
    from reckon.crew import runs

    with runs._pointer_lock(run_id):
        current = runs.read_pointer(run_id)
        phase = _phase_of(current)
        if release:
            if phase != "held":
                raise CrewError(
                    f"cannot release request {run_id!r}: it is {phase}, not held"
                )
            hold_record = dict(current.get("queue_hold") or {})
            prior = str(hold_record.get("prior_phase") or "")
            if prior not in ("queued", "awaiting-upstream"):
                raise CrewError(f"request {run_id!r} has no readable prior phase")
            started = parse_utc(hold_record.get("started_at"))
            queued_at = parse_utc(current.get("queued_at"))
            ended = datetime.now(UTC)
            if started is not None and queued_at is not None:
                current["queued_at"] = (queued_at + (ended - started)).isoformat()
            current["phase"] = prior
            current.pop("queue_hold", None)
            current["queue_released_at"] = ended.isoformat()
            # Keep the closed hold where the start is still in hand. A later
            # launch reads it to record how long the request it started was
            # held; without this only the release survives, and the span the
            # hold covered is unrecoverable once the block is removed.
            if hold_record.get("started_at"):
                history = list(current.get("queue_hold_history") or ())
                history.append({**hold_record, "ended_at": ended.isoformat()})
                current["queue_hold_history"] = history
        else:
            if phase == "held":
                if not awaiting and not decision:
                    return {"run_id": run_id, "phase": phase, "unchanged": True}
                hold_record = dict(current.get("queue_hold") or {})
                hold_record.update(_hold_target(awaiting=awaiting, decision=decision))
                current["queue_hold"] = hold_record
                runs._write_json(runs.pointer_path(run_id), current)
                return {
                    "run_id": run_id,
                    "phase": phase,
                    "reason": str(hold_record.get("reason") or ""),
                    "awaits": hold_record.get("awaits", ""),
                    "decision_id": hold_record.get("decision_id", ""),
                }
            if phase not in ("queued", "awaiting-upstream"):
                raise CrewError(
                    f"cannot hold request {run_id!r}: it is {phase or 'unrecorded'}; "
                    "use crew stop for a launched run"
                )
            current["queue_hold"] = {
                "prior_phase": phase,
                "started_at": _now(),
                "reason": reason,
                **_hold_target(awaiting=awaiting, decision=decision),
            }
            current["phase"] = "held"
        runs._write_json(runs.pointer_path(run_id), current)
    hold_record = current.get("queue_hold") or {}
    return {
        "run_id": run_id,
        "phase": current["phase"],
        "reason": reason,
        "awaits": hold_record.get("awaits", ""),
        "decision_id": hold_record.get("decision_id", ""),
    }


def _hold_target(*, awaiting: str, decision: str) -> dict[str, str]:
    """The naming a hold carries beside its reason: what it waits on and why."""
    target: dict[str, str] = {}
    target_value = str(awaiting or "").strip().lower()
    if target_value:
        target["awaits"] = target_value
    identifier = str(decision or "").strip()
    if identifier:
        target["decision_id"] = identifier
    return target


def hold(
    run_id: str | None = None,
    *,
    plan: str | None = None,
    session: str | None = None,
    reason: str = "",
    project: str | None = None,
    awaiting: str = "",
    decision: str = "",
) -> dict[str, Any]:
    """Pause waiting requests without losing their brief, waits or priority.

    A hold changes one pointer through that pointer's own lock, as a
    reprioritise does, and never takes the admission lock: a pass can hold that
    lock for its whole length, and a steering verb that waited on it would be
    unusable exactly when a coordinator needs to shrink the queue the pass is
    working through. The launch re-reads the request's phase before it starts
    the run, so a request held while a pass is deciding is not launched by it.

    A hold that names the lead as what it waits on is refused unless it cites a
    complete decision record, and the check runs before any pointer is written
    so a refused hold holds nothing. Every other hold is unchanged.

    A ``--plan`` hold also writes the plan-level record, whether or not the plan
    has a waiting request: the service must not queue a plan a coordinator has
    kept out, and it decides that from the plan rather than from whatever
    requests happen to exist at the moment it passes. A plan with no waiting
    request is otherwise the case a hold could not reach at all, which is the
    gap that left an unreviewed plan's sections queued with nothing to stop
    them.
    """
    identifier = _lead_hold_record(awaiting, decision)
    held_plan = None
    if plan:
        held_plan = hold_plan(
            _plan_hold_target(run_id, project, plan),
            plan,
            reason=reason,
        )
    ids = _selected_requests(
        run_id, plan, session, project, release=False, allow_none=bool(plan)
    )
    changed = [
        _change_hold(
            request,
            release=False,
            reason=reason,
            awaiting=awaiting,
            decision=identifier,
        )
        for request in ids
    ]
    result: dict[str, Any] = {"held": changed, "count": len(changed)}
    if held_plan is not None:
        result["plan"] = held_plan
    return result


def _plan_hold_target(
    run_id: str | None, project: str | None, plan: str | None = None
) -> str:
    """The project a plan hold is recorded under.

    A hold is filed under the project its requests name, so a caller that names
    only one request still records the plan hold where the service reads it. A
    caller naming only the plan is answered from the mounts, which is what lets
    a coordinator hold a plan that has no request to name a project from.
    """
    if project:
        return str(project)
    if run_id:
        record = _read_request(run_id, None)
        along = str(record.get("project") or "")
        if along:
            return along
    if plan:
        registered = _project_of_plan(plan)
        if registered:
            return registered
    raise CrewError(
        "holding a plan needs --project, or --run whose request names its "
        "project, or a plan name registered in mounts.json"
    )


def _project_of_plan(plan: str) -> str:
    """The mounted project whose plans directory holds this plan, if any."""
    try:
        from reckon._store import _mounts_path

        registered = json.loads(_mounts_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    for project, docs_dir in (registered or {}).items():
        if (Path(str(docs_dir)) / "plans" / f"{plan}.html").is_file():
            return str(project)
    return ""


def release(
    run_id: str | None = None,
    *,
    plan: str | None = None,
    session: str | None = None,
    reason: str = "",
    project: str | None = None,
) -> dict[str, Any]:
    """Restore held requests to their previous phase and paused starvation age.

    Like a hold, a release writes only the pointer it changes and takes no
    admission lock, so a coordinator can return work to the queue while a pass
    runs. A ``--plan`` release also removes the plan-level hold, which is what
    lets the service queue the plan on its next pass.
    """
    released_plan = None
    if plan:
        released_plan = release_plan(
            _plan_hold_target(run_id, project, plan), plan, reason=reason
        )
    ids = _selected_requests(
        run_id, plan, session, project, release=True, allow_none=bool(plan)
    )
    changed = [
        _change_hold(identifier, release=True, reason=reason) for identifier in ids
    ]
    result: dict[str, Any] = {"released": changed, "count": len(changed)}
    if released_plan is not None:
        result["plan"] = released_plan
    return result
