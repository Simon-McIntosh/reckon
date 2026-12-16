# ruff: noqa: I001, UP035
from __future__ import annotations
import json
import math
import sys
import uuid
from dataclasses import (
    dataclass,
    field,
)
from pathlib import (
    Path,
)
from typing import (
    Any,
    Iterable,
    Mapping,
)
from reckon import (
    _store,
    capability,
    flight,
    ledger,
)
from reckon.crew import (
    bar as bar_module,
)
from reckon.crew import (
    lane_document as _lane_document,
)
from reckon.crew import (
    prescription as prescription_module,
)
from reckon.crew.node import (
    _SAFE_ID,
    BudgetHold,
    CrewError,
    NodeValidation,
    ScopeConflict,
    TaskNode,
    PlanReviewMissingError,
    done_when_warnings,
    normalize_section,
    parse_duration,
    role_may_write_repository_paths,
    validate_node,
)
from reckon.crew.prompts import (
    domain_rules_block,
)
from reckon.crew.refusals import (
    format_refusal,
)
from reckon.crew.routing import (
    _agent_configuration,
    _competence_verdict,
    _fleet_script,
    require_plan_reviewed,
    require_plan_section_visible,
    resolve_dispatch_authority,
    resolve_dispatch_ledger_root,
    resolve_role,
    resolve_role_override,
    resolved_time_budget,
    resolved_time_ceiling,
)
from reckon.crew.runs import (
    list_live,
    new_run_id,
    read_pointer,
    run_dir,
    watch_state,
)
from reckon.crew.recovery import (
    _resolve_commit,
)


@dataclass
class DispatchPlan:
    """Everything a dispatch resolved, before anything on disk has changed.

    Separating resolution from effect is what lets a dry run be the *same*
    decision as a real dispatch rather than a second implementation of it: a
    caller can see the routing, the filled-in defaults and the verdict without
    a worktree or a process existing.
    """

    run_id: str
    backend: str
    launch: str
    backend_settings: dict[str, Any]
    node: TaskNode
    budget_ceiling: str
    validation: NodeValidation
    execution_fit: capability.ExecutionFit
    token_budget: int | None = None
    local: bool = False
    project: str = ""
    warnings: list[str] = field(default_factory=list)
    done_when_warnings: list[dict[str, str]] = field(default_factory=list)
    competence: dict[str, Any] | None = None
    authority: dict[str, Any] | None = None
    live_conflicts: list[dict[str, Any]] | None = None
    admission: dict[str, Any] | None = None
    directory_claim_acceptances: list[dict[str, Any]] | None = None
    sandbox_write_roots: tuple[Path, ...] | None = None
    requested_backend: str | None = None
    default_backend: str | None = None
    section_routing: dict[str, Any] | None = None
    lane_declaration: dict[str, Any] | None = None
    lane_reading: dict[str, Any] | None = None
    lane_gate: dict[str, Any] | None = None
    lane_allowance: dict[str, Any] | None = None
    orchestrator_lane_stop: dict[str, Any] | None = None
    orchestrator_lane_override: dict[str, str] | None = None
    lane_advisory: dict[str, Any] | None = None
    health_review: dict[str, Any] | None = None
    plan_review_hold: str | None = None
    open_endedness: float | None = None
    picker_selection: dict[str, Any] | None = None
    route: str = "shadow"
    route_override: str | None = None
    watch: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        agent = _stamp_agent_display(
            _agent_configuration(self.backend, self.launch, self.backend_settings),
            self.backend_settings,
        )
        if self.local:
            agent["local"] = True
        payload = {
            "agent": agent,
            "backend": self.backend,
            "picker_selection": self.picker_selection,
            "route": self.route,
            "route_override": self.route_override,
            "default_backend": self.default_backend,
            "execution_fit": self.execution_fit.as_dict(),
            "launch": self.launch,
            "local": self.local,
            "lane_advisory": (
                None if self.lane_advisory is None else dict(self.lane_advisory)
            ),
            "health_review": (
                None if self.health_review is None else dict(self.health_review)
            ),
            "lane_declaration": (
                None if self.lane_declaration is None else dict(self.lane_declaration)
            ),
            "lane_reading": (
                None if self.lane_reading is None else dict(self.lane_reading)
            ),
            "lane_gate": (None if self.lane_gate is None else dict(self.lane_gate)),
            "lane_allowance": (
                None if self.lane_allowance is None else dict(self.lane_allowance)
            ),
            "plan_review_hold": self.plan_review_hold,
            "node": self.node.as_dict(),
            "brief": _brief_record(self.node, project=self.project),
            "orchestrator_lane_stop": (
                None
                if self.orchestrator_lane_stop is None
                else dict(self.orchestrator_lane_stop)
            ),
            "orchestrator_lane_override": (
                None
                if self.orchestrator_lane_override is None
                else dict(self.orchestrator_lane_override)
            ),
            "requested_backend": self.requested_backend,
            "run_id": self.run_id,
            "section_routing": (
                None if self.section_routing is None else dict(self.section_routing)
            ),
            "sandbox": {
                "tier": self.backend_settings.get("sandbox"),
                "write_roots": (
                    None
                    if self.sandbox_write_roots is None
                    else [str(path) for path in self.sandbox_write_roots]
                ),
            },
            "time_budget": self.node.time_budget,
            "token_budget": self.token_budget,
            "validation": self.validation.as_dict(),
            "write_paths": list(self.node.write_paths),
            "warnings": list(self.warnings),
            "done_when_warnings": [dict(item) for item in self.done_when_warnings],
        }
        if self.competence is not None:
            payload["competence"] = dict(self.competence)
        if self.authority is not None:
            payload["authority"] = dict(self.authority)
        if self.live_conflicts is not None:
            payload["live_conflicts"] = [dict(item) for item in self.live_conflicts]
        if self.admission is not None:
            payload["admission"] = dict(self.admission)
            payload["record_assignment"] = {
                "state": "unevaluated",
                "fields": "all",
                "wave": "unevaluated",
            }
        if self.directory_claim_acceptances is not None:
            payload["directory_claim_acceptances"] = [
                dict(item) for item in self.directory_claim_acceptances
            ]
        if self.watch is not None:
            payload["watch"] = dict(self.watch)
        return payload


def _backend_serving_picked_model(
    config: Mapping[str, Any], *, backend_name: str, model: str
) -> tuple[str, str | None, str | None]:
    """Return the backend whose lane serves the model a picker route chose.

    A picker route names a lane's own backend with the chosen model beside it,
    so applying the pick means resolving that model to the entry that serves it
    through the same resolver ``--model`` narrows a named pair with
    (``ledger.backend_serving_model``). A model the lane does not declare is
    refused with that resolver's message rather than launched as the lane
    default, which would run one model while the run records another.
    """
    backends = config.get("backends") or {}
    picked = backends.get(backend_name)
    if not isinstance(picked, Mapping):
        # No layer defines the picked backend: routing resolves a missing
        # backend moments later with the routing context a caller needs.
        return backend_name, None, None
    lane = str(picked.get("lane") or "")
    if not lane:
        # A backend that declares no lane carries its own model directly, so
        # there is no lane-and-model pair for the pick to narrow.
        return backend_name, None, None
    try:
        return ledger.backend_serving_model(config, lane=lane, model=model)
    except ValueError as exc:
        raise CrewError(str(exc)) from exc


def _offered_local_backend(
    selection: Mapping[str, Any] | None, config: Mapping[str, Any]
) -> str | None:
    """The local backend among a picker answer's offered candidates, or ``None``.

    A picker answer lists the candidates it weighed, each marked with the lane
    it names. A hold whose offered candidates include the local lane is a wait
    for that lane, not a refusal, so the caller continues the request there. The
    local backend is the configured ``local_backend``; a candidate is local when
    the picker marked it so, or when its backend names the configured local lane.
    """
    if selection is None:
        return None
    local_backend = str(config.get("local_backend") or "").strip()
    if local_backend:
        for candidate in selection.get("offered") or ():
            if not isinstance(candidate, Mapping):
                continue
            name = str(candidate.get("backend") or "")
            if candidate.get("local") is True or name == local_backend:
                return name or local_backend
    return None


def continue_hold_on_its_offered_local_lane(
    *,
    picker_selection: Mapping[str, Any] | None,
    config: Mapping[str, Any],
    route: str | None,
    due: str | None = None,
    urgency: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Continue a picker hold onto the local lane it offered, as the launch does.

    A hold whose offered candidates include the local lane is a wait for that
    lane rather than a refusal, and the dispatching path continues the request
    there instead of raising a budget hold. Resolving the same answer here is
    what makes a preview route where the launch routes: a validating caller that
    skipped this step reported a hold for a node the launch dispatched.

    Returns the selection to resolve with, and the picker's own hold answer when
    the request was continued onto the lane it offered — ``None`` for the second
    value when the selection stands as given.
    """
    if (
        picker_selection is None
        or resolve_dispatch_route(config, route) != "picker"
        or str(picker_selection.get("action") or "") != "hold"
    ):
        return picker_selection, None
    local_backend = _offered_local_backend(picker_selection, config)
    lifted_serving_lane = any(
        isinstance(candidate, Mapping)
        and not candidate.get("local")
        and not candidate.get("reasons")
        and candidate.get("worker_slots") != 0
        and (candidate.get("congestion") or {}).get("lift")
        for candidate in picker_selection.get("offered") or ()
    )
    if not local_backend or ((due or urgency) and lifted_serving_lane):
        return picker_selection, None
    continued = {
        **picker_selection,
        "action": "route",
        "backend": local_backend,
        "local": True,
    }
    return continued, dict(picker_selection)


# How many times the estimate a default fence must reach before the dispatch
# stops mentioning it. A caller who names no --time-budget gets whatever the
# role overlay resolves, and the shipped implement figure is minutes where a
# plan section may declare hours, so the two are compared here rather than
# discovered by a worker stopped with most of its work undone.
FENCE_ESTIMATE_SHARE = 4.0


def _hours_label(hours: float) -> str:
    """Render hours the way a duration is written: ``6h``, ``0.25h``."""
    whole = int(hours)
    return f"{whole}h" if hours == whole else f"{hours:g}h"


def _section_estimate_hours(
    node: TaskNode,
    *,
    project: str,
    repo: str | Path | None,
    authority: Mapping[str, Any] | None,
) -> float | None:
    """Return the hours a node's named plan section declares.

    Only the plan's location is resolved here; the section's declared effort is
    read the way the picker reads it, so the two agree on what a section of a
    plan costs. Anything that goes wrong answers with nothing rather than
    raising, because an advisory estimate that could refuse a dispatch would be
    a gate nobody asked for.
    """
    from reckon.resources import (
        ResourceCollision,
        resolve_resource,
    )

    if not node.section.strip() or not node.plan.strip():
        return None
    if repo is None and authority is None:
        return None
    try:
        resolved = dict(
            authority or resolve_dispatch_authority(project, Path(str(repo)).resolve())
        )
        docs_dir = Path(str(resolved["plan"]["docs"])).resolve()
        resource = resolve_resource(
            docs_dir, project, node.plan, "plan", include_archived=False
        )
        if resource is None:
            return None
        # The section record and its finite-positive test are the picker's own
        # read, reused rather than restated, so one section's declared effort
        # is charged the same way whether the picker sizes a node or this
        # advisory does.
        from reckon.crew.picker import _section_effort_hours

        return _section_effort_hours(resource.path, node.section)
    except (
        CrewError,
        ledger.LedgerError,
        OSError,
        ResourceCollision,
        KeyError,
        TypeError,
        ValueError,
    ):
        return None


def _estimate_hours(
    node: TaskNode,
    *,
    project: str,
    repo: str | Path | None,
    authority: Mapping[str, Any] | None,
) -> float | None:
    """Return the node's own estimated hours, else its named section's effort."""
    try:
        own = float(node.estimated_hours)
    except (TypeError, ValueError):
        own = 0.0
    if math.isfinite(own) and own > 0:
        return own
    return _section_estimate_hours(
        node, project=project, repo=repo, authority=authority
    )


def _budget_seconds(value: Any) -> float | None:
    """The seconds a flight layer declares under ``time_budget``, else None."""
    if value is None or value == "":
        return None
    try:
        return float(parse_duration(str(value)))
    except (CrewError, TypeError, ValueError):
        return None


def _role_budget_layers(
    overlay: Mapping[str, Any], role: str, spec_level: str
) -> list[tuple[str, Any]]:
    """Every time budget a role's overlay declares, with the key declaring it.

    The entries are in the order ``_effective_backend`` applies them — the
    role's own figure, then its per-spec-level overlay, then its
    per-capability-class overlays — so a later entry is the one that survives
    an earlier one.
    """
    layers: list[tuple[str, Any]] = []
    if overlay.get("time_budget"):
        layers.append((f"roles.{role}.time_budget", overlay.get("time_budget")))
    by_level = overlay.get("by_spec_level")
    level = by_level.get(spec_level) if isinstance(by_level, Mapping) else None
    if isinstance(level, Mapping) and level.get("time_budget"):
        layers.append(
            (
                f"roles.{role}.by_spec_level.{spec_level}.time_budget",
                level.get("time_budget"),
            )
        )
    by_class = overlay.get("by_capability_class")
    if isinstance(by_class, Mapping):
        for class_name in sorted(str(name) for name in by_class):
            entry = by_class[class_name]
            if isinstance(entry, Mapping) and entry.get("time_budget"):
                layers.append(
                    (
                        f"roles.{role}.by_capability_class.{class_name}.time_budget",
                        entry.get("time_budget"),
                    )
                )
    return layers


def _time_budget_layer_key(
    config: Mapping[str, Any],
    backend: Mapping[str, Any],
    *,
    backend_name: str,
    node: TaskNode,
    budget: str,
) -> str:
    """Return the key declaring ``budget``, the figure this run resolved.

    Every layer that declares a time budget is listed in the order
    ``_effective_backend`` applies them, and the last one whose declared figure
    is this run's own is named, because a later layer overwrites an earlier.
    Naming the layer a value came from rather than the first key holding any
    budget is what keeps a reader from editing a layer that supplied nothing.
    """
    seconds = _budget_seconds(budget)
    if seconds is None:
        return ""
    declared: list[tuple[str, Any]] = []
    fences = config.get("fences")
    if isinstance(fences, Mapping) and fences.get("time_budget"):
        declared.append(("fences.time_budget", fences.get("time_budget")))
    backend_layer = (config.get("backends") or {}).get(backend_name)
    if isinstance(backend_layer, Mapping) and backend_layer.get("time_budget"):
        declared.append(
            (f"backends.{backend_name}.time_budget", backend_layer.get("time_budget"))
        )
    role = str(node.role or "")
    overlay = (config.get("roles") or {}).get(role)
    if isinstance(overlay, Mapping):
        declared += _role_budget_layers(overlay, role, str(node.spec_level or ""))
    lane_name = str(backend.get("lane") or "")
    model_key = str(backend.get("model_key") or "")
    if lane_name and model_key:
        lane = (config.get("lanes") or {}).get(lane_name) or {}
        declared_model = (lane.get("models") or {}).get(model_key) or {}
        if isinstance(declared_model, Mapping) and declared_model.get("time_budget"):
            declared.append(
                (
                    f"lanes.{lane_name}.models.{model_key}.time_budget",
                    declared_model.get("time_budget"),
                )
            )
    named = ""
    for key, value in declared:
        if _budget_seconds(value) == seconds:
            named = key
    return named


def _default_fence_under_estimate_warning(
    config: Mapping[str, Any],
    backend: Mapping[str, Any],
    *,
    backend_name: str,
    node: TaskNode,
    named_budget: str,
    default_budget: str,
    project: str,
    repo: str | Path | None,
    authority: Mapping[str, Any] | None,
) -> str | None:
    """Warn when a default fence is far below the work the node estimates.

    Nothing is returned unless the caller named no ``--time-budget``, the
    resolved fence came from a default, and that default is under a quarter of
    the node's estimate, so the one case with something to say is the one this
    speaks in. The estimate is the node's own figure, else the hours its named
    section declares — never the plan's total, which is the same figure for
    every section of a plan.
    """
    if str(named_budget or "").strip() or not str(default_budget or "").strip():
        return None
    hours = _estimate_hours(node, project=project, repo=repo, authority=authority)
    if hours is None:
        return None
    try:
        seconds = parse_duration(str(default_budget))
    except CrewError:
        return None
    if seconds * FENCE_ESTIMATE_SHARE >= hours * 3600:
        return None
    layer = _time_budget_layer_key(
        config, backend, backend_name=backend_name, node=node, budget=default_budget
    )
    from_where = f" from {layer}" if layer else ""
    return (
        f"node {node.id} names no --time-budget, so the default fence "
        f"{default_budget}{from_where} is under a quarter of the "
        f"{_hours_label(hours)} this node estimates; pass --time-budget "
        f"{_hours_label(float(math.ceil(hours)))} so the run is not stopped "
        "with most of the work undone"
    )


#: One entry per advisory line already printed, keyed by the run it was
#: printed for. A dispatch that falls back to the caller's own budget resolves
#: the same node twice under one run id, so without this the same sentence
#: reaches the notice channel twice for one run.
_ANNOUNCED_FENCE_WARNINGS: set[tuple[str, str]] = set()


def _announce_fence_warning(run_id: str, line: str) -> None:
    """Print one advisory fence line to the notice channel, once per run."""
    fingerprint = (str(run_id), line)
    if fingerprint in _ANNOUNCED_FENCE_WARNINGS:
        return
    _ANNOUNCED_FENCE_WARNINGS.add(fingerprint)
    print(line, file=sys.stderr)


def resolve_brief_source(source: str, repo: str | Path | None) -> str:
    """Resolve a brief path named at dispatch into an absolute one.

    The brief a run reads is the path its request stores, and the launcher that
    reads it is not always the shell that named it: a queued request is launched
    by the admit service from the directory that service was started in. A path
    kept as typed would resolve there against nothing.

    The request's repository is the root a coordinator dispatches from, so a
    relative path is read against it. A request that names no repository keeps a
    path resolved against the dispatching process's own directory, which is
    where a coordinator's relative path was meant. An absolute path is returned
    unchanged so a resume or a re-launch reads exactly the path it was given.
    """
    text = str(source or "").strip()
    if not text:
        return ""
    path = Path(text).expanduser()
    if path.is_absolute():
        return str(path)
    base = Path(repo).expanduser() if repo is not None else Path.cwd()
    return str((base / path).resolve())


def plan_dispatch(
    *,
    node: TaskNode,
    config: Mapping[str, Any],
    locked_decisions: Iterable[str] = (),
    peer_scopes: Mapping[str, Iterable[str]] | None = None,
    run_id: str | None = None,
    project: str = "",
    repo: str | Path | None = None,
    base: str = "HEAD",
    execution_override: bool = False,
    orchestrator_lane_reason: str | None = None,
    authority: Mapping[str, Any] | None = None,
    report_live_conflicts: bool = False,
    local: bool = False,
    backend_override: str | None = None,
    default_backend_override: str | None = None,
    declared_backend: str | None = None,
    member: str = "",
    allow_unreviewed_plan: bool = False,
    queue_review_owed: bool = False,
    session: str = "",
    watch_required: bool = False,
    watch_override: bool = False,
    repairs: str = "",
    accept_directory_claim: bool = False,
    route: str | None = None,
    picker_selection: Mapping[str, Any] | None = None,
) -> DispatchPlan:
    """Resolve routing and defaults for one node and judge it. No side effects.

    Mutates only the node it was handed, filling the defaults a dispatch would
    fill — the time budget from the resolved fence and the manifest path from
    the run directory — so the verdict is the one a real dispatch would reach.

    ``backend_override`` and ``default_backend_override`` re-resolve the role's
    own overlay against a caller-requested backend instead of the configured
    default. Keeping both request surfaces here makes them inherit the same
    disagreement refusal and every later check this function performs
    (execution fit, sandbox reachability, and write-path scope).
    """
    if not _SAFE_ID.fullmatch(node.id):
        raise CrewError(f"node id {node.id!r} must match {_SAFE_ID.pattern}")
    if node.spec_level not in ("", "exact", "guided", "open"):
        raise CrewError(
            f"spec level {node.spec_level!r} is not one of exact, guided, open, "
            "or empty (undeclared)"
        )
    fleet_gate = _dispatch_fleet_gate()
    if fleet_gate["state"] in _LANE_GATE_WAITING_STATES:
        raise LanePaused(fleet_gate)
    require_worker_scratch_headroom(config)
    # Proven here rather than at worktree creation so that a dry run, whose
    # documented job is to validate the call, cannot report a dispatchable
    # node that the real dispatch then refuses on a missing precondition.
    _fleet_script()
    # A dry run must reach the verdict the real dispatch reaches, and the real
    # dispatch refuses a repository that is not the project's mount, so the
    # same resolution runs here. A caller that named no repository keeps its
    # ``None``: only the dispatch path turns that into the mount.
    if repo is not None and project_mount_repository(project) is not None:
        repo = resolve_project_repository(project, repo)
    # A node naming a plan section names its authority, and the section already
    # states the measure, the sizing, the specification level and the mutation
    # its check must fail against. Every field the node left unsaid is taken
    # from the section here, before the fence fills the defaults beneath it, so
    # the section's own estimate is what a section-only dispatch runs on.
    if project and node.plan and node.section:
        from reckon.crew.dispatch_sections import apply_section_defaults

        work_root = repo if repo is not None else project_mount_repository(project)
        if work_root is not None:
            apply_section_defaults(node, project=project, repo_root=work_root)
    # The run a --repairs dispatch repairs must already have landed, so the
    # declaration is judged here, beside the other preconditions, before a
    # worktree, pointer or process exists. A dry run reaches the same refusal
    # because this is the one place the check runs.
    if repairs:
        _require_repairs_target(project, repairs, authority=authority)
    requested_backend = str(backend_override or default_backend_override or "").strip()
    route_override = route
    route = resolve_dispatch_route(config, route)
    selection_absent = route == "picker" and picker_selection is None
    if selection_absent:
        # A caller reaches this function without a selection whenever it does
        # not run dispatch's own picker step — a validating dry run, or an
        # internal re-dispatch. The route still has to resolve, so fall back to
        # the routing that would have run without the picker and record why the
        # picker's answer is absent rather than refusing the whole dispatch.
        picker_selection = _picker_fallback("picker-selection-absent", "")
    if route == "picker" and picker_selection is not None:
        action = str(picker_selection.get("action") or "")
        if action == "hold":
            raise BudgetHold(
                {
                    "held": True,
                    "reason": _picker_refusal_reasons(picker_selection),
                    "picker_selection": dict(picker_selection),
                }
            )
        named_backend = (
            str(picker_selection["backend"])
            if action == "route" and picker_selection.get("backend")
            else ""
        )
        if named_backend:
            requested_backend = named_backend
            # A route may name a model beside its lane's own backend, so the
            # pick is applied the same way ``--model`` narrows a named pair: the
            # model resolves to the lane entry that serves it rather than the
            # lane's default, which would launch sol while recording astra.
            picked_model = str(picker_selection.get("model") or "").strip()
            if picked_model:
                requested_backend, model_lane, model_key = (
                    _backend_serving_picked_model(
                        config, backend_name=named_backend, model=picked_model
                    )
                )
                if model_lane and model_key:
                    config = flight.select_lane_model(
                        config, requested_backend, model_lane, model_key
                    )
        elif action in ("route", "refuse", "fallback"):
            # The picker names no backend it can route to — it refused, its route
            # carries no backend, or it fell back — so the dispatch continues
            # exactly as deterministic routing would: the configured default
            # stands in and the gates below produce their own refusal or hold.
            # A picker that finds nothing eligible must never make a refuse worse
            # than the deterministic routing it replaces. The selection stays
            # recorded on the run so the reader sees the picker found nothing.
            # A caller that already named a backend keeps its request; otherwise
            # the configured default stands in, which is the routing a
            # deterministic dispatch would have resolved on its own.
            if not selection_absent:
                requested_backend = str(config.get("default_backend") or "")
        else:
            raise CrewError(f"picker returned unknown action {action!r}")
    # The configured local lane, named here so a ``--local`` dispatch has one
    # concrete backend to agree or disagree with. The CLI has already merged it
    # into ``default_backend``, so this is the same value role routing would
    # fall through to; reading it directly is what makes the flag a request
    # rather than a silent default a member's harness can displace.
    local_backend_name = str(config.get("local_backend") or "").strip() if local else ""
    caller_declared_backend = str(
        requested_backend if declared_backend is None else declared_backend
    ).strip()
    # The command passes an empty string when its option is omitted. ``None``
    # belongs to internal callers that did not invoke that routing surface.
    if member and (
        local or backend_override is not None or default_backend_override is not None
    ):
        # A caller that named a lane and no repository reaches this function
        # with ``None``, while the launching path resolves the project's
        # registered mount before it ever gets here. Resolving the same mount
        # here keeps the validating and launching answers one decision, and a
        # project with no registered mount still refuses with the flag named.
        if repo is None:
            repo = resolve_project_repository(project, None)
        member_authority = dict(
            authority or resolve_dispatch_authority(project, Path(repo).resolve())
        )
        roster_member = ledger.member(
            project,
            member,
            root=resolve_dispatch_ledger_root(member_authority),
        )
        if roster_member is None:
            raise CrewError(
                format_refusal(
                    "D14",
                    f"project {project!r} has no crew member {member!r}; register it "
                    "with `reckon crew member add` before dispatching to it",
                )
            )
        member_harness = str(roster_member.get("harness") or "").strip()
        # A ``--local`` request names the local lane, so a member whose harness
        # is a different backend cannot run the node: refuse rather than let the
        # harness silently displace the flag and report a local run that landed
        # on a metered lane.
        if (
            local_backend_name
            and member_harness
            and member_harness != local_backend_name
        ):
            raise CrewError(
                format_refusal(
                    "D15",
                    f"--local resolves the configured local backend "
                    f"{local_backend_name!r}, but crew member {member!r} declares "
                    f"harness {member_harness!r}",
                )
            )
        if requested_backend and member_harness and requested_backend != member_harness:
            raise CrewError(
                format_refusal(
                    "D15",
                    f"dispatch requests backend {requested_backend!r}, but crew member "
                    f"{member!r} declares harness {member_harness!r}",
                )
            )
        requested_backend = requested_backend or member_harness
    # Only a dispatch with no caller or roster request may fall through to role
    # and default routing. A wrong lane that announces itself costs one
    # redispatch; a wrong lane that reports success can look merely quiet
    # indefinitely.
    section_routing: dict[str, Any] | None = None
    if requested_backend:
        backend_name, backend = resolve_role_override(
            config, node.role, node.spec_level, requested_backend
        )
    else:
        # The section's own record steers the lane, so a section that keeps
        # costing attempts lands on the class its count earns without anyone
        # deciding it by hand. A node with no readable record resolves exactly
        # as role routing always resolved it, and so does one whose rule raised
        # while being read: the failure is recorded instead of the lane, since a
        # rule that cannot be resolved must not stop a node dispatching.
        section_routing = _dispatch_section_routing(
            config,
            node=node,
            project=project,
            repo=repo,
            authority=authority,
        )
        if section_routing is None or section_routing.get("failure") is not None:
            backend_name, backend = resolve_role(config, node.role, node.spec_level)
        else:
            backend_name = str(section_routing["backend"])
            backend = dict(section_routing["backend_settings"])
    launch_kind = backend.get("launch")
    if launch_kind not in ("cli", "in-harness"):
        raise CrewError(
            format_refusal(
                "D22",
                f"backend {backend_name!r} declares launch {launch_kind!r}; "
                "expected 'cli' or 'in-harness'",
            )
        )
    # A placement's declared requirements are checked here rather than at
    # launch, so a dry run reports what a real dispatch would and the refusal
    # lands before a worktree, a pointer or a job exists. A requirement the
    # target node cannot see fails inside the worker and reads as a worker
    # defect, which is the reading this refuses to hand anyone.
    check_placement_requirements(backend.get("placement"), backend_name=backend_name)
    # Local is a property of where the dispatch actually landed, not of the
    # flag the caller passed: a request that resolved onto another backend — a
    # budget fallback, or a lane the caller named alongside the flag — is not a
    # local run and must not be recorded as one.
    local_resolved = bool(
        local and local_backend_name and backend_name == local_backend_name
    )
    named_budget = str(node.time_budget or "")
    default_budget = resolved_time_budget(config, backend)
    budget_ceiling = resolved_time_ceiling(config)
    default_token_budget = _resolved_token_budget(config, backend)
    node.time_budget = node.time_budget or default_budget
    node.section = normalize_section(node.section)
    # A launch reads the brief from the path the request stored, and a queued
    # request is launched by the admit service from the directory that service
    # was started in. A relative path kept as typed would resolve there against
    # nothing, so the request would refuse on every pass and read queued while
    # it could never run. Resolving once here, against the request's own
    # repository, is the path every launcher then reads.
    node.brief = resolve_brief_source(node.brief, repo)
    # A plan-review finding its author answered ``carried`` is work this node
    # owes, so it is appended to the node's done-when here rather than edited
    # into the plan: editing the plan reopens the review gate, whose next review
    # raises the next finding. Every dispatch path reaches this point, so a
    # carried finding is delivered once per dispatch of its section and never to
    # another section's node. A section with no carried finding, and a node with
    # no plan section, are untouched.
    if node.section and node.plan and project:
        from reckon.crew import plan_review as plan_review_module

        node.done_when = plan_review_module.with_carried_findings(
            node.done_when,
            plan_review_module.carried_findings_for_section(
                project,
                node.plan,
                node.section,
            ),
        )
    resolved_run_id = run_id or new_run_id(node.id)
    durable_manifest = str(run_dir(resolved_run_id) / "manifest.md")
    caller_manifest = bool(node.manifest_path)
    node.manifest_path = node.manifest_path or durable_manifest
    warnings = list(getattr(config, "warnings", ()))
    if caller_manifest and _path_is_tmpfs(node.manifest_path):
        warnings.append(
            f"manifest path {node.manifest_path!r} is on tmpfs; use the durable "
            f"default {durable_manifest!r} so delivery survives session cleanup"
        )
    from reckon.crew.dispatch_admission import bind_run_delivery_paths

    node.write_paths = bind_run_delivery_paths(
        node.write_paths, run_dir(resolved_run_id)
    )
    if not node.write_paths:
        node.write_paths = _resolved_write_paths(
            backend, run_directory=run_dir(resolved_run_id)
        )
    node.peer_scopes = {
        name: list(paths) for name, paths in (peer_scopes or {}).items()
    }
    execution_fit = capability.assess_execution_fit(
        node.done_when,
        role=node.role,
        execution_capable=backend.get("execution_capable"),
        override=execution_override,
    )
    verdict = validate_node(
        node,
        locked_decisions=locked_decisions,
        budget_ceiling=budget_ceiling,
        execution_capable=backend.get("execution_capable"),
        override=execution_override,
        repository=Path(repo).resolve() if repo is not None else None,
    )
    # Judged on the scope the node itself declares, before the shared landing
    # paths are appended to it below. The three of those are dispatch's own
    # bookkeeping -- every node on a plan carries them -- so counting them as
    # the node's artifacts would score every node on a plan above the
    # prescribed band the bar's local outcome is defined by, and the band would
    # describe nothing rather than the work.
    open_endedness = open_endedness_score(node)
    plan_review_hold = None
    resolved_authority: dict[str, Any] | None = None
    sandbox_write_roots: tuple[Path, ...] | None = None
    if verdict.ok and repo is not None:
        resolved_authority = dict(
            authority or resolve_dispatch_authority(project, repo)
        )
        # A landing grant is for a role that lands work in the tree. Sandbox
        # writability is necessary but not sufficient: a verifier role's
        # sandbox can write the worktree (the `test` role is `worktree-full`),
        # yet promotion refuses a verifier commit that touches any repository
        # path. Gating on the role predicate as well keeps the default fragment
        # scope and the promotion refusal reading one authority, so a verifier
        # is never offered a repository write path it cannot land.
        if role_may_write_repository_paths(node.role) and _can_write_worktree(
            backend,
            repository=Path(repo).resolve(),
            run_directory=run_dir(resolved_run_id),
        ):
            _grant_landing_write_paths(
                node,
                project=project,
                authority=resolved_authority,
                warnings=warnings,
            )
        _require_write_paths_in_authority(node, resolved_authority)
        if node.brief.strip():
            # A brief is authority text whether it stands alone or beside a
            # plan section, so its digest is taken either way. It is taken
            # from the run's own stored copy whenever dispatch has made one —
            # a later read (a lane change, a resume) rebuilds the node from the
            # pointer, and the source path a coordinator handed in may be a
            # scratch file no longer on disk. At first dispatch no copy exists
            # yet, so the source is read.
            node.brief_sha256 = _brief_digest(
                readable_brief_source(node),
                block=domain_rules_block(project=project, node=node),
            )
        if not node.plan.strip():
            # A brief alone names no committed plan section, so the gates that
            # join a node to a base blob and a stored review have nothing to
            # read and are skipped around their call sites rather than inside
            # the shared gate. A brief beside a plan section takes the plan
            # branch below: the plan is still the authority the gates read.
            resolved_authority["plan"] = {
                **resolved_authority["plan"],
                "base_sha": "",
            }
        else:
            plan_commit = require_plan_section_visible(
                node=node,
                project=project,
                repo=repo,
                base=base,
                authority=resolved_authority,
            )
            try:
                review_warning = require_plan_reviewed(
                    node=node,
                    project=project,
                    repo=repo,
                    authority=resolved_authority,
                    allow_unreviewed=allow_unreviewed_plan,
                    enforce=flight.plan_review_gate_enforces(config),
                )
            except PlanReviewMissingError as exc:
                if not queue_review_owed:
                    raise
                plan_review_hold = str(exc)
                review_warning = None
            if review_warning is not None:
                warnings.append(review_warning)
            resolved_authority["plan"] = {
                **resolved_authority["plan"],
                "base_sha": plan_commit,
            }
            overlap_warning = _done_when_plan_overlap_warning(
                node=node,
                project=project,
                authority=resolved_authority,
                plan_commit=plan_commit,
            )
            if overlap_warning is not None:
                warnings.append(overlap_warning)
        sandbox_write_roots, sandbox_findings = _sandbox_reachability(
            node,
            backend=backend,
            repository=Path(repo).resolve(),
            run_directory=run_dir(resolved_run_id),
        )
        # A declared input the repository does not hold refuses the dispatch,
        # because the node would read a tree that lacks what it named. A
        # model-building node that names nothing its result is checked against
        # is admitted with the gap recorded instead: the lint reaches the caller
        # on the warning channel, so it does not cost the fit it was meant to
        # save, and the same split is what a node rebuilt from its record
        # reports.
        admission_refusals, admission_warnings = admission_refusals_and_warnings(
            sandbox_findings
        )
        warnings.extend(admission_warnings)
        if admission_refusals:
            verdict = NodeValidation(
                ok=False,
                findings=[*verdict.findings, *admission_refusals],
            )
    lane_declaration: dict[str, Any] | None = None
    lane_advisory: dict[str, Any] | None = None
    health_review: dict[str, Any] | None = None
    if verdict.ok:
        ledger_root = (
            resolve_dispatch_ledger_root(resolved_authority)
            if resolved_authority is not None
            else None
        )
        observation = (
            _dispatch_lane_observation(
                project,
                root=ledger_root,
                config=config,
                backend_name=backend_name,
                backend=backend,
            )
            if backend.get("budget_check")
            else None
        )
        lane_declaration = _lane_declaration_evidence(
            declared_backend=caller_declared_backend,
            resolved_backend=backend_name,
            observation=observation,
        )
        lane_advisory = _dispatch_lane_advisory(
            backend_name=backend_name,
            metered=not ledger.is_unmetered_backend(backend_name),
            observation=observation,
            node=node,
            cheaper_lane={"lane": None, "state": "not_evaluated", "detail": ""},
        )
        if lane_advisory["state"] == "emitted":
            lane_advisory["cheaper_lane"] = _lane_advisory_cheaper_lane(
                _lane_advisory_ledger_runs(project, ledger_root),
                resolved_lane=backend_name,
                role=node.role,
                spec_level=node.spec_level,
                configured_lanes=sorted(
                    str(name) for name in (config.get("backends") or {})
                ),
            )
        if backend.get("budget_check") and not caller_declared_backend:
            verdict = NodeValidation(
                ok=False,
                findings=[
                    *verdict.findings,
                    _lane_declaration_finding(
                        backend_name=backend_name,
                        observation=observation,
                        alternatives=_unmetered_dispatch_alternatives(
                            config, role=node.role, spec_level=node.spec_level
                        ),
                    ),
                ],
            )
        health_review = _dispatch_health_review(
            project=project,
            plan=str(node.plan or ""),
            session=session,
            node=node,
            root=repo,
        )
    if not verdict.ok:
        verdict = NodeValidation(
            ok=False,
            findings=[
                {
                    **finding,
                    "detail": format_refusal("D07", str(finding["detail"])),
                }
                for finding in verdict.findings
            ],
        )
    lane_reading = _dispatch_lane_reading(backend)
    lane_gate = _dispatch_lane_gate(backend)
    lane_allowance = _dispatch_lane_allowance(
        backend,
        session=session,
        weights_configured=flight.fair_use_weights_configured(config),
    )
    orchestrator_lane_stop = _dispatch_orchestrator_lane_stop(
        backend_name=backend_name,
        backend=backend,
        config=config,
        role=node.role,
        spec_level=node.spec_level,
    )
    reason = (
        None
        if orchestrator_lane_reason is None
        else str(orchestrator_lane_reason).strip()
    )
    if reason == "":
        raise CrewError("--allow-orchestrator-lane requires a non-empty reason")
    if reason and orchestrator_lane_stop["state"] != "declared":
        raise CrewError(
            f"resolved lane {backend_name!r} does not declare "
            f"{ORCHESTRATOR_LANE_DECLARATION_KEY}; --allow-orchestrator-lane "
            "override does not apply"
        )
    orchestrator_lane_override = None
    if reason and orchestrator_lane_stop["state"] == "declared":
        orchestrator_lane_override = {"lane": backend_name, "reason": reason}
        orchestrator_lane_stop = {
            **orchestrator_lane_stop,
            "state": "overridden",
            "severity": "overridden",
            "reason": reason,
        }
    resolution = DispatchPlan(
        run_id=resolved_run_id,
        backend=backend_name,
        launch=str(launch_kind),
        backend_settings=backend,
        node=node,
        project=project,
        budget_ceiling=budget_ceiling,
        token_budget=default_token_budget,
        validation=verdict,
        execution_fit=execution_fit,
        local=local_resolved,
        warnings=warnings,
        done_when_warnings=done_when_warnings(node.done_when),
        authority=resolved_authority,
        requested_backend=requested_backend or None,
        default_backend=str(config.get("default_backend") or "") or None,
        section_routing=(
            None
            if section_routing is None
            else _section_routing_evidence(section_routing)
        ),
        lane_declaration=lane_declaration,
        lane_reading=lane_reading,
        lane_gate=lane_gate,
        lane_allowance=lane_allowance,
        orchestrator_lane_stop=orchestrator_lane_stop,
        orchestrator_lane_override=orchestrator_lane_override,
        lane_advisory=lane_advisory,
        health_review=health_review,
        plan_review_hold=plan_review_hold,
        open_endedness=open_endedness,
        # A resolved plan records the picker answer only when the route used it.
        # A shadow (or deterministic) preview reads the same whatever the picker
        # happened to say, so two dry runs of one node differ in no field the
        # picker touched; a routed preview keeps the decision it routed by, minus
        # the per-call measurements that differ between two asks.
        picker_selection=(
            _reportable_picker_selection(picker_selection)
            if route == "picker"
            else None
        ),
        route=route,
        route_override=route_override,
    )
    if orchestrator_lane_stop["state"] == "declared":
        # The stop reaches the warnings a caller reads and the record a later
        # reader opens, so a run that spent an orchestrator lane carries the
        # fact whether or not anyone read the dispatch payload at the time.
        resolution.warnings.append(_orchestrator_lane_stop_line(orchestrator_lane_stop))
    if verdict.ok and repo is not None:
        resolution.competence = _competence_verdict(
            resolution=resolution, project=project, repo=Path(repo).resolve()
        )
        if report_live_conflicts:
            repo_root = Path(repo).resolve()
            candidate_scope = _candidate_scope_entries(
                node, project=project, repo=repo_root, authority=resolved_authority
            )
            claims = _repository_scope_claims(
                candidate_paths=(entry[2] for entry in candidate_scope),
                candidate_repositories=(
                    entry[0] for entry in candidate_scope if entry[0] is not None
                ),
            )
            # The directory-claim judgement reads exactly the rows the
            # exclusive-claim walk produced at base, so the granted report
            # below adds rows to the record but nothing it adds can drop a
            # refusal or judge a collision the walk never saw.
            refusal_rows = _live_conflict_rows(
                node,
                project=project,
                repo=repo_root,
                authority=resolved_authority,
                claims=claims,
                disregarded=resolution.warnings,
                include_granted_landing=False,
            )
            resolution.live_conflicts = _live_conflict_rows(
                node,
                project=project,
                repo=repo_root,
                authority=resolved_authority,
                claims=claims,
                disregarded=resolution.warnings,
            )
            directory_rows = [
                row
                for row in refusal_rows
                if _live_conflict_is_a_directory_claim(row, repo_root)
            ]
            if directory_rows:
                if accept_directory_claim:
                    resolution.directory_claim_acceptances = [
                        {
                            "candidate_path": entry["left_path"],
                            "claimed_path": row["claimed_path"],
                            "run_id": row["run_id"],
                            "node": row["node"],
                            "project": row.get("project", project),
                        }
                        for row in directory_rows
                        for entry in row["paths"]
                    ]
                    resolution.warnings.extend(
                        _directory_claim_acceptance_line(entry)
                        for entry in resolution.directory_claim_acceptances
                    )
                else:
                    for row in directory_rows:
                        for entry in row["paths"]:
                            alternatives = _directory_claim_alternatives(
                                node,
                                repo=repo_root,
                                candidate=entry["left_path"],
                                claim_path=row["claimed_path"],
                            )
                            resolution.warnings.append(
                                _directory_claim_warning_line(
                                    candidate=entry["left_path"],
                                    claimed_path=row["claimed_path"],
                                    run_id=row["run_id"],
                                    node_id=row["node"],
                                    alternatives=alternatives,
                                )
                            )
                    resolution.validation = NodeValidation(
                        ok=False,
                        findings=[
                            *resolution.validation.findings,
                            {
                                "property": "write-scope",
                                "detail": (
                                    "a declared directory write path overlaps a "
                                    "live claim; declare the files the brief "
                                    "names, or pass --accept-directory-claim"
                                ),
                            },
                        ],
                    )
            try:
                _raise_repository_scope_conflict(
                    node,
                    project=project,
                    repo=repo_root,
                    authority=resolved_authority,
                    claims=claims,
                    disregarded=resolution.warnings,
                    # The dry run judges the same claims the launch will, so it has
                    # to judge them with the same base: without its own base it
                    # refuses a dispatch cut from a stopped holder's chain tip that
                    # the launch admits, and a caller reading the verdict would act
                    # on a refusal the real dispatch never makes.
                    base_revision=_resolve_commit(repo_root, base),
                    **_directory_claim_acceptance_kwargs(accept_directory_claim, []),
                )
            except ScopeConflict as exc:
                resolution.admission = {
                    "state": "refused",
                    "error": "scope-conflict",
                    "detail": str(exc),
                    "conflicting_run_id": exc.run_id,
                    "conflicting_node_id": exc.node_id,
                    "candidate_path": exc.candidate_path,
                    "claimed_path": exc.claimed_path,
                }
            else:
                resolution.admission = {"state": "admitted"}
    resolution.sandbox_write_roots = sandbox_write_roots
    # A dry run must reach the verdict a real dispatch reaches, so the watcher
    # gate is evaluated here too when the caller asks for it. It reads the
    # watcher state and never starts a producer — arming is the real dispatch's
    # effect, and a validating caller must not leave one behind. An attached
    # session passes, a released one is warned and proceeds, and one that never
    # registered a follower is refused, exactly as the launching path decides.
    if watch_required and not watch_override and session and str(launch_kind) == "cli":
        preview = watch_state(project, session=session)
        # Only a live watcher settles the delivery question; without a producer
        # the real dispatch may still arm one, so a validating caller leaves the
        # verdict to the launch rather than reporting a refusal it cannot know.
        if preview["watcher_live"]:
            delivery = "monitor"
            attached = bool(preview["session_attached"])
            # The real admission reports host delivery in two cases, and the
            # dry run mirrors both without its one forbidden write. A waiting
            # host attaches the session on the real request, so the delivery
            # that request would reach is read from the host's own liveness
            # rather than by asking it. A session a follower already runs is
            # host delivery only when the host's own census names that follower,
            # which is how the real dispatch tells a host's follower from one a
            # coordinator armed by hand.
            if not attached and _session_host_waiting():
                delivery = "host"
                attached = True
            elif _session_host_runs_follower(
                project, session, (preview.get("follower") or {}).get("pid")
            ):
                delivery = "host"
            admission = _watcher_delivery_admission(
                project,
                {**dict(preview), "session_attached": attached},
                session=session,
                launch_kind=str(launch_kind),
                delivery=delivery,
            )
            if admission:
                resolution.warnings.append(admission)
            resolution.watch = {
                "delivery": delivery,
                "predicted": True,
                "watcher_live": True,
                "session": session,
                "session_attached": attached,
            }
    # Emitted after the competence verdict, and never for a node this dispatch
    # refuses: a refused node is never launched, so the fence it would have run
    # under cannot stop anything and the line is advice with no run to advise.
    if resolution.competence is None or resolution.competence.get("allowed"):
        fence_warning = _default_fence_under_estimate_warning(
            config,
            backend,
            backend_name=backend_name,
            node=node,
            named_budget=named_budget,
            default_budget=default_budget,
            project=project,
            repo=repo,
            authority=authority,
        )
        if fence_warning is not None:
            resolution.warnings.append(fence_warning)
            _announce_fence_warning(resolution.run_id, fence_warning)
    # A pick still running at its bound leaves the request with no route the
    # router weighed. It is stored and asked again at launch rather than placed
    # on the configured default: a dispatch that never asked is a dispatch that
    # never routed, and the coordinator is told where it waits.
    if (
        route == "picker"
        and isinstance(picker_selection, Mapping)
        and picker_selection.get("awaiting_pick")
        and resolution.validation.ok
        and not report_live_conflicts
    ):
        raise _awaiting_pick_hold(
            resolution,
            picker_selection=picker_selection,
            config=config,
            repo=repo,
            session=session,
        )
    return resolution


def _awaiting_pick_hold(
    resolution: DispatchPlan,
    *,
    picker_selection: Mapping[str, Any],
    config: Mapping[str, Any],
    repo: str | Path | None,
    session: str,
    comment: str = "",
    dispatch_options: Mapping[str, Any] | None = None,
) -> Exception:
    """Store an unanswered pick's request and report where it waits.

    The request is written through the shape's one owner,
    ``dispatching.requests._queued_request_record``, so a request held for an
    unanswered pick is stored exactly as every other held request is: the same
    keys, the due and urgency carried off the request options, and the picker
    selection passed through by the owner rather than copied here. The launch
    reads the marker this hold stored and asks the router again.
    """
    from datetime import UTC, datetime

    from reckon.crew.dispatch_admission import LaneHeld
    from reckon.crew.dispatching.requests import _queued_request_record
    from reckon.crew.runs import queue_dispatch as store_request
    from reckon.flight import queue_max_requests

    marker = dict(picker_selection.get("awaiting_pick") or {})
    step = str(marker.get("step") or "pick")
    detail = str(marker.get("detail") or "the pick did not answer at its bound")
    node = resolution.node
    options = {
        **dict(dispatch_options or {}),
        "project": resolution.project,
        "plan_slug": node.plan,
        "section": node.section,
        "session": session,
        "comment": comment,
        "route": "picker",
        "picker_selection": dict(picker_selection),
    }
    record = _queued_request_record(
        run_id=resolution.run_id,
        project=resolution.project,
        node=node,
        repo_root=Path(str(repo or "")),
        session=session,
        backend_name=resolution.backend,
        launch_kind=resolution.launch,
        lane_allowance={
            "reason": "awaiting-pick",
            "detail": detail,
            "step": step,
            "bound_seconds": marker.get("bound_seconds"),
        },
        dispatch_options=options,
        queued_at=datetime.now(UTC).isoformat(),
        local=bool(resolution.local),
    )
    queued, position = store_request(record, max_requests=queue_max_requests(config))
    held = LaneHeld(
        {
            "detail": (
                f"awaiting-pick: the router had not answered at the "
                f"{marker.get('bound_seconds')}s bound (step {step}); the "
                "request is queued and picked again when it launches"
            ),
            "reason": "awaiting-pick",
        }
    )
    held.queued = {
        "run_id": str(queued.get("run_id") or resolution.run_id),
        "position": position,
        "phase": str(queued.get("phase") or "queued"),
        "backend": resolution.backend,
        "reason": "awaiting-pick",
        "awaiting_pick": {"step": step, "detail": detail},
    }
    return held


def _resolved_wave_id(project: str, session: str, requested: str) -> str:
    """Return an explicit wave or the newest non-empty wave in this session."""
    if requested:
        return requested
    for record in reversed(list_live(project=project)):
        if str(record.get("session") or "") != session:
            continue
        if wave := str(record.get("wave") or ""):
            return wave
    return f"wave-{uuid.uuid4().hex}"


# How much of its own shape a node leaves a worker to decide, per declared
# input, each banded on that one axis. Declared here rather than inferred from
# a node's name, and declared as a total order over each vocabulary so a score
# can be compared against a bar that moves. A value outside a map bands at the
# middle rather than at an extreme: an unrecognised level or role is not
# evidence of a maximally open-ended node, and scoring one as though it were
# would move a dispatch off the metered lane on a typo.
SPEC_LEVEL_OPENNESS = {"exact": 0.0, "guided": 0.5, "open": 1.0}
ROLE_OPENNESS = {
    "cleanup": 0.0,
    "documentation": 0.0,
    "review": 0.0,
    "test": 0.0,
    "verify": 0.0,
    "implement": 0.5,
    "design": 1.0,
    "investigate": 1.0,
}
UNKNOWN_OPENNESS = 0.5


def open_endedness_score(node: TaskNode) -> float:
    """Score how much of its own shape a node leaves a worker to decide.

    The bar admits a node to the metered lane on this score, so it is read from
    what dispatch already holds about the node and nothing else: the
    specification level the node declares, its role, and how completely it is
    prescribed. The last is the prescription module's own judgement, read rather
    than restated -- it names every property the node fails, and the score reads
    that fraction rather than a second opinion about it.

    The prescription verdict selects the band and the declared inputs order a
    node within it. That is the arrangement in which the two constants the
    design already fixes agree exactly: the prescription module decides whether
    a node is prescribed at all, and the bar's ``PRESCRIBED_MAX`` is the top of
    the band a prescribed node scores inside. So a node failing any property
    scores above the band however fixed its level and role look, which is what
    keeps work that is not prescribed off the free lane, and a node failing none
    scores inside it however open those look, which is what makes prescription
    decidable before the window is read and a prescribed node never held at a
    full one. Below the band the third input is identically zero, so the two
    declared inputs are averaged across the band's own width; above it the
    failures take half the remaining scale and the declared inputs the other
    half, since the third input is the one the evidence behind the score is
    about and it is what the two bands are told apart by.

    The score is reported rounded, because rows are compared against one another
    and last-bit noise would make two identically shaped nodes read as
    different. A maximally prescribed node scores exactly zero and a node
    leaving everything to invent scores exactly one, so the two ends the bar
    names are the two ends of this scale rather than approximations of them.
    """
    prescribed = prescription_module.judge_prescribed(node)
    failures = [str(name) for name in prescribed.get("failures") or ()]
    properties = prescription_module.PRESCRIBED_PROPERTIES
    declared = (
        SPEC_LEVEL_OPENNESS.get(
            str(node.spec_level or "").strip().lower(), UNKNOWN_OPENNESS
        )
        + ROLE_OPENNESS.get(str(node.role or "").strip().lower(), UNKNOWN_OPENNESS)
    ) / 2.0
    if not failures:
        return round(bar_module.PRESCRIBED_MAX * declared, 6)
    failed = len(failures) / len(properties) if properties else 0.0
    return round(
        bar_module.PRESCRIBED_MAX
        + (1.0 - bar_module.PRESCRIBED_MAX) * (declared + failed) / 2.0,
        6,
    )


def _plan_impl_at_dispatch(
    project: str, plan: str, root: str | Path | None
) -> float | None:
    """Read the authored implementation fraction for promotion-time comparison.

    Imported lazily because the promotion module imports this one at module
    load; the reader lives there so the value recorded here and the value
    compared at promotion come from one implementation.
    """
    from reckon.crew.promotion import plan_impl_at

    return plan_impl_at(project, plan, root)


def _repairs_ledger_root(
    project: str, authority: Mapping[str, Any] | None
) -> Path | None:
    """Resolve the checkout owning the ledger a --repairs target is read from.

    The dispatch path already carries a resolved authority; a dry run may not,
    so the project's registered docs mount is the fallback. ``None`` leaves
    ``ledger.load`` its config-home default rather than making the refusal
    depend on a resolution that failed for an unrelated reason.
    """
    if authority is not None:
        return resolve_dispatch_ledger_root(authority)
    try:
        docs = flight.mounted_project_docs().get(project)
    except flight.FlightConfigError:
        return None
    if docs is None:
        return None
    return docs.parent.resolve()


def _require_repairs_target(
    project: str, repairs: str, *, authority: Mapping[str, Any] | None
) -> None:
    """Refuse a --repairs target that is not a promoted run of this project.

    A repair declares that the plan movement its predecessor produced carries
    forward, so the named run must already be in this project's ledger — the
    bookkeeping it inherits exists only for a run that has landed. An unknown
    run, a run still in flight, and a run from another project are three
    distinct mistakes, refused separately so the caller reads which one it made
    rather than a generic rejection. A ledger that cannot be read is a fourth:
    the target may well be promoted in it, so refusing it as an unknown run
    would state a cause the check never established. That refusal names the
    ledger and the error the read reported.
    """
    target = str(repairs or "").strip()
    if not target:
        return
    root = _repairs_ledger_root(project, authority)
    if _SAFE_ID.fullmatch(target):
        try:
            from reckon.crew.open_run_index import row_for_run

            target_row = row_for_run(project, target, root)
        except (ledger.LedgerError, _store.CorruptEnvelopeError) as exc:
            raise CrewError(
                f"--repairs {target!r} cannot be checked: the ledger at "
                f"{ledger.ledger_path(project, root)} could not be read ({exc}); "
                "a ledger whose history cannot be read is not proof the run is "
                "absent, so repair the ledger before dispatching a repair "
                "against it"
            ) from exc
        if target_row is not None:
            return
        try:
            pointer = read_pointer(target)
        except CrewError:
            pointer = None
        if isinstance(pointer, Mapping):
            owner = str(pointer.get("project") or "").strip()
            if owner and owner != project:
                raise CrewError(
                    f"--repairs {target!r} belongs to project {owner!r}, not "
                    f"{project!r}; a repair is declared against this project's "
                    "own ledger"
                )
            raise CrewError(
                f"--repairs {target!r} is not yet promoted in project "
                f"{project!r}; a repair names a run that has already landed, "
                "so retire it with `reckon crew complete` first"
            )
    raise CrewError(
        f"--repairs {target!r} names no run in project {project!r}'s ledger; the "
        "promoted run this dispatch would repair does not exist"
    )


def _lane_allowance_unknown(detail: str) -> dict[str, Any]:
    """The allowance decision when no slot figure and no headroom could be read."""
    return {
        "state": "unknown",
        "allowance": None,
        "source": "none",
        "rests_on_observed_window": False,
        "held": False,
        "verdict": _lane_document.UNKNOWN,
        "headroom": None,
        "session": "",
        "reason": detail,
        "detail": detail,
    }


# The router averages its slot arithmetic over a window it reports as
# ``observed_seconds``, and it reports that window from its first reading. A
# slot figure is therefore used only when that window is positive: a zero or
# negative figure states that no window has been observed, and a figure resting
# on no history is read exactly as a block that states no window at all, so the
# allowance falls back to headroom, which needs none.
#: Live runs the lane may hold for each request its gate serves at once. The
#: router's slot figure divides served requests by live runs, and a saturated
#: gate serves exactly its width however many runs are waiting, so under load
#: that figure cannot shed runs. A run admitted past this multiple only queues
#: at the gate, where every model turn waits and its time budget still runs.
LIVE_RUNS_PER_GATE_WIDTH = 2.0


def _live_run_cap(document: object) -> tuple[float, float, float] | None:
    """The live-run ceiling, the gate width and the live runs the lane publishes.

    ``None`` when the document states no gate width or no live-run count, so a
    lane that does not publish them is admitted as before.
    """
    if not isinstance(document, Mapping):
        return None
    admission = document.get("admission")
    if not isinstance(admission, Mapping):
        return None
    utilisation = admission.get("utilisation")
    width = (
        _metric_number(utilisation.get("width"))
        if isinstance(utilisation, Mapping)
        else None
    )
    live = _metric_number(admission.get("live_runs"))
    if width is None or width <= 0 or live is None:
        return None
    return LIVE_RUNS_PER_GATE_WIDTH * width, width, live


def _lane_worker_allowance(
    document: object, *, session: str, weights_configured: bool = False
) -> dict[str, Any]:
    """Choose the extra-worker allowance the lane's router grants this session.

    The router's own arithmetic is the authority and its own preference orders
    the choice, most specific first: the session's share from the admission
    block's ``sessions`` map when that map lists this session; the
    ``new_session_worker_slots`` share when the map is present and does not
    list it; the global ``worker_slots``; and, only when no slot figure is
    published, the request ``headroom`` read as a worker count. A slot figure
    is used as the router published it once the block states a positive window
    it was averaged over; a window of zero or below is no history, so the
    allowance falls back to headroom, which needs none, exactly as it does when
    the block states no window at all.

    ``weights_configured`` states that fair-use weights are declared, at which
    point the split of slots between sessions is reckon's own setting: the
    per-session figures are skipped and the allowance is read lane-wide from
    ``worker_slots``, so a session's share of the router is never what holds
    its queued work.

    An allowance of zero or less *holds*: the router has granted no room and
    the reason names the router's own verdict. An allowance that could not be
    read holds nothing, because absence of a signal is not exhaustion. Reckon
    does no fairness arithmetic of its own: every figure carried here is one
    the router published.

    The ``source`` label is prose for a reader. A caller that must decide
    *whether* the figure rests on observed history reads
    ``rests_on_observed_window`` instead: the structured field is true exactly
    when the allowance was taken from a router slot figure inside the block
    that states the window it was averaged over, and it stays true for every
    spelling of the label, so no caller needs to match the label's text.
    """
    reading = _lane_document.read_lane_document(document)
    admission = _lane_document.read_lane_admission(document)
    headroom = _metric_number(reading.get("headroom"))
    verdict = str(reading.get("admission_verdict") or _lane_document.UNKNOWN)
    verdict_reason = str(reading.get("admission_reason") or "")
    session_id = str(session or "").strip()

    observed = admission.get(_lane_document.ADMISSION_OBSERVED_SECONDS_KEY)
    history_is_trusted = (
        isinstance(observed, (int, float))
        and not isinstance(observed, bool)
        and observed > 0
    )

    allowance: int | float | None = None
    source = "none"
    if admission.get("present") and history_is_trusted:
        sessions_present = bool(admission.get("sessions_present")) and not (
            weights_configured
        )
        listed = (
            admission["sessions"].get(session_id)
            if sessions_present and session_id
            else None
        )
        if listed is not None:
            share = _metric_number(listed.get("worker_slots"))
            if share is not None:
                allowance = share
                source = "the session's own worker slots"
        elif sessions_present:
            share = _metric_number(
                admission.get(_lane_document.ADMISSION_NEW_SESSION_WORKER_SLOTS_KEY)
            )
            if share is not None:
                allowance = share
                source = "the new-session worker slots"
        if allowance is None:
            share = _metric_number(
                admission.get(_lane_document.ADMISSION_WORKER_SLOTS_KEY)
            )
            if share is not None:
                allowance = share
                source = (
                    "the lane-wide worker slots"
                    if weights_configured
                    else "the global worker slots"
                )
    # Captured before the headroom fallback: only a figure taken inside the
    # trusted-window block above rests on observed history, and headroom --
    # which needs no window -- never does.
    rests_on_observed_window = allowance is not None

    if allowance is None and headroom is not None:
        allowance = headroom
        source = "the request headroom"

    if allowance is None:
        detail = str(admission.get("detail") or reading.get("detail") or "").strip()
        detail = detail or "no worker-slot figure and no headroom were published"
        return _lane_allowance_unknown(detail) | {"session": session_id}

    capped = _live_run_cap(document)
    if capped is not None:
        cap, width, live = capped
        room = cap - live
        if room < allowance:
            allowance = room
            source = (
                f"the live-run cap of {cap:g} ({LIVE_RUNS_PER_GATE_WIDTH:g} times the "
                f"gate width of {width:g}) less {live:g} live runs"
            )

    held = allowance <= 0
    grant = (
        f"the lane's router grants {allowance:g} extra workers to session "
        f"{session_id or 'unidentified'} ({source})"
    )
    if held:
        reason = f"{grant}; the router's own verdict is {verdict}"
        if verdict_reason and verdict_reason != _lane_document.UNKNOWN:
            reason = (
                f"{grant}; the router's own verdict is {verdict} — {verdict_reason}"
            )
        state = "held"
    else:
        reason = grant
        detail = (
            reason
            if admission.get("present")
            else f"{reason}; no admission block was published"
        )
        state = "measured"
    return {
        "state": state,
        "allowance": allowance,
        "source": source,
        "rests_on_observed_window": rests_on_observed_window,
        "held": held,
        "verdict": verdict,
        "headroom": headroom,
        "session": session_id,
        "reason": reason,
        "detail": reason if held else detail,
    }


def _dispatch_lane_allowance(
    backend: Mapping[str, Any], *, session: str, weights_configured: bool = False
) -> dict[str, Any] | None:
    """Read the resolved lane's published allowance for this coordinator session.

    A backend may declare ``lane_document``, the local JSON the lane publishes
    about itself. The document is resolved through the shared lane reader and
    the allowance is chosen from the router's own figures.
    ``weights_configured`` says fair-use weights are declared, so the allowance
    is the lane-wide figure rather than this session's share: the split between
    sessions is then reckon's setting and never holds a session's queued work.
    An absent
    declaration returns ``None`` -- a lane that publishes nothing has nothing
    to hold on -- and a document that cannot be read or parsed resolves to an
    unknown allowance that holds nothing, because absence of a signal is not
    exhaustion.
    """
    declared = backend.get("lane_document")
    if not declared:
        return None
    path = Path(str(declared)).expanduser()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return _lane_allowance_unknown(
            f"lane document {str(path)!r} cannot be read — {exc}"
        )
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        return _lane_allowance_unknown(
            f"lane document {str(path)!r} is not valid JSON — {exc}"
        )
    if not isinstance(payload, Mapping):
        return _lane_allowance_unknown(
            f"lane document {str(path)!r} is not a JSON object"
        )
    decision = _lane_worker_allowance(
        payload, session=session, weights_configured=weights_configured
    )
    return _advisory_unless_paused(decision, backend)


def _advisory_unless_paused(
    decision: dict[str, Any], backend: Mapping[str, Any]
) -> dict[str, Any]:
    """Release a lane hold the backend declares advisory, except a pause.

    A backend whose ``lane_allowance`` is ``advisory`` sends every request past
    the router's width to wait in the router's own queue, where the gate keeps
    it off the engine. Holding the dispatch as well would keep that queue
    shallow, so the lane drains as soon as its coordinators stop feeding it.
    The figures stay on the decision for every reader. A paused gate admits
    nothing in either mode, so a pause still holds.
    """
    if str(backend.get("lane_allowance") or "").strip() != "advisory":
        return decision
    if not decision.get("held") or str(decision.get("verdict") or "") == "paused":
        return decision
    reason = (
        f"{decision.get('reason')}; the backend's lane allowance is advisory, "
        "so the request waits in the router's queue rather than here"
    )
    # The allowance is withdrawn as well as the hold: the admission pass holds a
    # session whose allowance reads zero or less, whatever the hold flag says.
    # The router's figure stays readable under its own key.
    return {
        **decision,
        "held": False,
        "state": "advisory",
        "allowance": None,
        "router_allowance": decision.get("allowance"),
        "reason": reason,
        "detail": reason,
    }


def _carry_declared_gate_documents(
    backend: dict[str, Any],
    record: Mapping[str, Any],
    config: Mapping[str, Any] | None,
) -> None:
    """Use the current lane's gate declarations when rebuilding a resumed run."""
    configured = ((config or {}).get("backends") or {}).get(
        str(record.get("backend") or "")
    )
    if not isinstance(configured, Mapping):
        return
    for key in ("gate_document", "lane_document"):
        if configured.get(key):
            backend[key] = configured[key]


from .dispatch_admission import (  # noqa: E402
    LanePaused,
    ORCHESTRATOR_LANE_DECLARATION_KEY,
    _LANE_GATE_WAITING_STATES,
    _brief_digest,
    _brief_record,
    _dispatch_fleet_gate,
    _dispatch_health_review,
    _dispatch_lane_advisory,
    _dispatch_lane_gate,
    _dispatch_lane_observation,
    _dispatch_lane_reading,
    _dispatch_orchestrator_lane_stop,
    _lane_advisory_cheaper_lane,
    _lane_advisory_ledger_runs,
    _lane_declaration_evidence,
    _lane_declaration_finding,
    _metric_number,
    _orchestrator_lane_stop_line,
    _path_is_tmpfs,
    _require_write_paths_in_authority,
    _resolved_token_budget,
    _resolved_write_paths,
    _sandbox_reachability,
    _unmetered_dispatch_alternatives,
    admission_refusals_and_warnings,
    check_placement_requirements,
    readable_brief_source,
)

from .dispatch_claims import (  # noqa: E402
    _can_write_worktree,
    _candidate_scope_entries,
    _directory_claim_acceptance_kwargs,
    _directory_claim_acceptance_line,
    _directory_claim_alternatives,
    _directory_claim_warning_line,
    _grant_landing_write_paths,
    _live_conflict_is_a_directory_claim,
    _live_conflict_rows,
    _raise_repository_scope_conflict,
    _repository_scope_claims,
)

from .dispatch_launch import (  # noqa: E402
    require_worker_scratch_headroom,
)

from .dispatch_peer import (  # noqa: E402
    _stamp_agent_display,
)

from .dispatch_picker import (  # noqa: E402
    _picker_fallback,
    _picker_refusal_reasons,
    _reportable_picker_selection,
    resolve_dispatch_route,
)

from .dispatch_sections import (  # noqa: E402
    _dispatch_section_routing,
    _done_when_plan_overlap_warning,
    _section_routing_evidence,
    project_mount_repository,
    resolve_project_repository,
)

from .dispatch_watch import (  # noqa: E402
    _session_host_runs_follower,
    _session_host_waiting,
    _watcher_delivery_admission,
)
