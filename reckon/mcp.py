# ruff: noqa: I001, PLC0414
"""reckon MCP server — stdio entrypoint.

Registers all reckon.* tools and delegates IO to _store.py.

Version-write contract mirrors POST /plan/<project>/<slug> in
~/Code/reckon/reckon/serve.py. Both rewrite the plan semantic HTML state atomically
using the same `version` optimistic-concurrency field.  The docs-server owns
the browser UI; this MCP server owns the agent IO path.  They coexist safely
because both use atomic .tmp rename.

For "index" and "project" slugs, the JSON-envelope backing (_version field)
remains canonical — sprints/milestones live there.

Usage (stdio, the Claude Code default):
    reckon mcp
    # or:
    python -m reckon.mcp

SDK note: this file uses the FastMCP pattern from mcp >= 1.0.0:
    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("reckon")
    @mcp.tool()
    def my_tool(...): ...
    mcp.run()
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin

# ── SDK import ─────────────────────────────────────────────────────────────
try:
    from mcp.server.fastmcp import FastMCP

    _HAS_MCP = True
except ImportError:
    _HAS_MCP = False
    FastMCP = None  # type: ignore[assignment,misc]

import reckon.crew.resumption as resumption_module
from reckon import served_code
from reckon.crew.follower_registration import follower_code_stamp
from reckon.mcp_crew_actions import CREW_WRITE_ACTIONS
from reckon import (
    _plan_html,
)
from reckon import (
    crew as crew_module,
)
from reckon import (
    flight as flight_module,
)

# Retained as a name on this module: a caller patches ``mcp.ledger_module`` to
# substitute the ledger a view reads, so the module object must stay reachable
# from here even though this file no longer calls it directly.
from reckon import ledger as ledger_module  # noqa: F401
from reckon._schema import (
    PlanState,
    gen_json_schema,
    is_section_identity,
    parse_plan_ref,
    section_depends_on,
    standalone_reason,
)
from reckon._store import (
    _docs_dir_for_project,
    _mounts_path as _mounts_path,
    _resolve_html_file,
    list_followups_across,
    list_questions_across,
    read_plan,
    state_path,
)
from reckon.capability import (
    map_legacy_capabilities,
)
from reckon.doccheck import SEVERITIES, audit_file, audit_lifecycle, audit_links
from reckon.crew.query import (
    RunQueryError,
    _refuse_unknown_fields,
    _refuse_unknown_live_fields,
    _requested_field_names,
    normalize_runs_scope,
    normalize_runs_source,
)
from reckon.mcp_views import (
    BLOCKER_STATE_KEY as _BLOCKER_STATE_KEY,
    ResourceSelector,
    ViewRequestError,
    audit_view,
    authored_plan_text,
    crew_view_name,
    discovery_view,
    error_response,
    names_one_project,
    normalize_roadmap_view,
    normalize_selector,
    normalize_view,
    resource_view,
    roadmap_view,
    serve_crew_view,
    storage_schema_for,
    with_change_set,
)

from reckon.project_state import (
    ProjectStateError,
    audit_project_state,
    legacy_index_path,
    resource_path,
)
from reckon.resources import (
    ResourceCollision,
    canonical_type,
    composed_provenance,
    content_provenance,
    iter_resources,
    resolve_resource,
    resource_map,
    resource_scan_scope,
)
from reckon.graph_target import resolve_graph_target
from reckon.roadmap import (
    GraphTargetError,
    build_roadmap,
    dependency_row_state,
    followup_wait_state,
)

# Names moved into sibling modules stay importable from reckon.mcp so that
# `from reckon.mcp import <name>` and attribute access by other modules keep
# resolving; the redundant aliases mark them as deliberate re-exports.
from reckon.mcp_deadlines import (
    DEADLINE_ENV as DEADLINE_ENV,
    LANDING_GRACE_ENV as LANDING_GRACE_ENV,
    LANDING_POLL_SECONDS as LANDING_POLL_SECONDS,
    LANDING_STAT_MARGIN_SECONDS as LANDING_STAT_MARGIN_SECONDS,
    READ_DEADLINE_ENV as READ_DEADLINE_ENV,
    READ_DEADLINE_SECONDS as READ_DEADLINE_SECONDS,
    RUN_ID_ENV as RUN_ID_ENV,
    WRITE_DEADLINE_ENV as WRITE_DEADLINE_ENV,
    WRITE_DEADLINE_SECONDS as WRITE_DEADLINE_SECONDS,
    WRITE_LANDING_GRACE_SECONDS as WRITE_LANDING_GRACE_SECONDS,
    _CLI_ANSWER_COMMANDS as _CLI_ANSWER_COMMANDS,
    _COMPUTING_WORK_FLOOR_SECONDS as _COMPUTING_WORK_FLOOR_SECONDS,
    _COMPUTING_WORK_FRACTION as _COMPUTING_WORK_FRACTION,
    _GUARDED_WRITE_HINT as _GUARDED_WRITE_HINT,
    _INFLIGHT_READS as _INFLIGHT_READS,
    _InflightBody as _InflightBody,
    _UNSET as _UNSET,
    _await_body as _await_body,
    _bounded_landing as _bounded_landing,
    _cause_of_timeout as _cause_of_timeout,
    _conflict_response as _conflict_response,
    _crew_call_kind as _crew_call_kind,
    _deadline_seconds as _deadline_seconds,
    _deadline_tool as _deadline_tool,
    _document_path_hint as _document_path_hint,
    _edit_success_response as _edit_success_response,
    _file_fingerprint as _file_fingerprint,
    _forget_read as _forget_read,
    _landing_grace_seconds as _landing_grace_seconds,
    _landing_state as _landing_state,
    _op_error_response as _op_error_response,
    _plan_path_hint as _plan_path_hint,
    _positive_seconds as _positive_seconds,
    _read_join_key as _read_join_key,
    _read_joining_running as _read_joining_running,
    _resolved_signature as _resolved_signature,
    _resource_reference as _resource_reference,
    _resource_title as _resource_title,
    _review_owed_fields as _review_owed_fields,
    _run_scoped_checkout as _run_scoped_checkout,
    _run_scoped_read_root as _run_scoped_read_root,
    _run_scoped_refusal as _run_scoped_refusal,
    _run_scoped_write_guard as _run_scoped_write_guard,
    _run_under_deadline as _run_under_deadline,
    _run_worktree as _run_worktree,
    _stale_plan_review as _stale_plan_review,
    _start_body as _start_body,
    _thread_cpu_seconds as _thread_cpu_seconds,
    _thread_run_wait_seconds as _thread_run_wait_seconds,
    _written_path as _written_path,
)
from reckon.mcp_discovery import (
    _STANDALONE_SET_PATH as _STANDALONE_SET_PATH,
    _aggregate_version as _aggregate_version,
    _apply_standalone_meta as _apply_standalone_meta,
    _audit_sprint_findings as _audit_sprint_findings,
    _bounded_edit_distance as _bounded_edit_distance,
    _discover_project as _discover_project,
    _discovery_state_root as _discovery_state_root,
    _discovery_summary as _discovery_summary,
    _extract_standalone_declaration as _extract_standalone_declaration,
    _filter_inventory as _filter_inventory,
    _finding as _finding,
    _index_discovery as _index_discovery,
    _index_project_summary as _index_project_summary,
    _inventory_row as _inventory_row,
    _list_plans as _list_plans,
    _matches_search as _matches_search,
    _plan_html_text as _plan_html_text,
    _rollup_counts as _rollup_counts,
    _sprint_item_slug as _sprint_item_slug,
    _summary_sprint_rows as _summary_sprint_rows,
    _tag_audit_findings as _tag_audit_findings,
    _tag_inventory as _tag_inventory,
    _unwired_plan_refusal as _unwired_plan_refusal,
)
from reckon.mcp_edit_plan import (
    _add_research as _add_research,
    _add_sprint_item as _add_sprint_item,
    _append_comment as _append_comment,
    _append_followup as _append_followup,
    _create_sprint as _create_sprint,
    _edit_plan as _edit_plan,
    _edit_plan_prose as _edit_plan_prose,
    _edit_plan_tool as _edit_plan_tool,
    _list_followups as _list_followups,
    _list_projects as _list_projects,
    _list_questions as _list_questions,
    _list_sprints as _list_sprints,
    _lock_decision as _lock_decision,
    _move_sprint_item as _move_sprint_item,
    _patch_plan as _patch_plan,
    _pending_limit_warning as _pending_limit_warning,
    _pending_plan_limit as _pending_plan_limit,
    _pending_plans as _pending_plans,
    _plans_nearest_to_closing as _plans_nearest_to_closing,
    _project_manifest as _project_manifest,
    _resolve_followup as _resolve_followup,
    _resolve_question as _resolve_question,
    _set_impl as _set_impl,
    _set_status as _set_status,
    _update_inventory_item as _update_inventory_item,
    _update_sprint as _update_sprint,
    _validate_working as _validate_working,
)


def _view_refusal(
    error: ViewRequestError,
    selector: ResourceSelector | None = None,
    operation: str = "read",
) -> dict[str, Any]:
    """Refuse a view the owning read's own validator rejected.

    Answered through :func:`reckon.mcp_views.error_response`, the contract a
    read's own ``ViewRequestError`` handler answers through, so an unknown view
    gets one response shape — ``error``, ``message``, ``operation`` and ``hint``
    — whichever path refuses it, and the accepted values stay in the message
    the validator composed.
    """

    return error_response(
        error.code,
        error.message,
        selector=selector,
        operation=operation,
        hint=error.hint,
    )


def _argument_selector(
    project: str | None, slug: str | None = None, doc_type: str | None = None
) -> ResourceSelector | None:
    """The typed identity a request's own arguments name, without a read.

    ``None`` when the request names no single resource — an unset or wildcard
    project — because a refusal is not the place to guess an identity that the
    resource scan has not confirmed.
    """

    if not project or project == "*":
        return None
    return ResourceSelector(
        project=project, type=canonical_type(doc_type), id=slug or ""
    )


def _crew_argument_refusal(
    view: str,
    *,
    fields: Iterable[str] | None,
    session: str | None,
    source: str,
    scope: str,
) -> dict[str, Any] | None:
    """Refuse a crew request whose only defect is an argument, before any read.

    A view outside the served set, a field no row answers and a scope or source
    outside the declared one each depend on nothing but the argument, so the
    refusal is raised here rather than left to the view, which reaches the same
    verdict only after it has read the pointers. The views' own validators are
    what decide a field, so the accepted set and the wording of its refusal have
    one owner: a field check that restated either could refuse a request the
    view answers, and a caller cannot act on a refusal that is wrong.
    """
    try:
        view = crew_view_name(view)
    except ViewRequestError as error:
        return _view_refusal(error)
    requested = _requested_field_names(fields)
    if requested:
        try:
            if view == "live":
                _refuse_unknown_live_fields(
                    requested, (), with_mine=session is not None
                )
            elif view == "runs":
                _refuse_unknown_fields(requested)
        except RunQueryError as error:
            return {"ok": False, "error": "crew_error", "detail": str(error)}
    if view == "runs":
        # Judged by the view's own validators, which normalise before they
        # compare: a raw membership test here would refuse 'ALL' or 'Project',
        # both of which the view serves.
        for normalize, value in (
            (normalize_runs_source, source),
            (normalize_runs_scope, scope),
        ):
            try:
                normalize(value)
            except RunQueryError as error:
                return {"ok": False, "error": "crew_error", "detail": str(error)}
    return None


_LOGGER = logging.getLogger("reckon.mcp")

# ── Stale-code guard ───────────────────────────────────────────────────────
#
# The server imports its classes once and keeps them for the life of the
# process. A checkout that later moves past those imports — a schema or a
# config shape that changed after the server started — is invisible to the
# loaded classes, so a call that reads the new config from disk validates it
# against the old classes and fails with a schema error that names nothing
# about the restart owed.
#
# Once the checkout has moved and can be trusted, the guard answers every call
# on the current code rather than only the calls that failed: an image that
# still runs returns the behaviour it was built with, and after a landing that
# is behaviour the tree no longer has, with nothing in the answer to say so.
# The child is warmed by its readiness probe rather than by a call, so a call
# made while it is still cold is served by the image and never waits on it.
#
# The client holds the session it initialised, so the process cannot be
# replaced the way the HTTP server is; the call is run against the checkout in
# a child interpreter whose answer stands in for the stale image's. That answer
# is returned whether it succeeded or failed, because a failure the current code
# gives is the caller's real answer and a reconnect would deliver the same one
# a turn later. The child runs the tool, not this guard, so the decision is
# made once, in the server the client is talking to. A changed tool signature
# is the one refusal, naming that tool, because the client holds the schema it
# connected with. When the stamp has not moved, or the tree is not trusted, the
# original failure is returned unchanged
# — a tree mid-merge must never take a running server down.
#
# The moved-checkout decision and its trust check are the served-code owner's,
# shared with the HTTP server, so the MCP loads only a tree the followers would
# themselves load and neither server carries a check of its own.
_SERVER_STARTED_AT = datetime.now(UTC)
_SERVER_CODE_STAMP = follower_code_stamp()

_RECONNECT_REMEDY = "reconnect the reckon MCP server: /mcp → reckon → reconnect"

#: The parameter names each registered tool answers to, recorded as it is
#: registered. A checkout that changes them cannot be answered in-process — the
#: client holds the schema it connected with — so the guard compares them before
#: running an answer on the current code.
_REGISTERED_TOOL_PARAMS: dict[str, tuple[str, ...]] = {}

#: The subset of each tool's parameters that carried no default when it was
#: registered. The guard hands these to the current code's probe with the names
#: above, so the child decides whether a change is compatible — an added
#: optional parameter needs no reconnect, but a registered one removed or made
#: required does, and only the child's rule can tell the two apart.
_REGISTERED_TOOL_REQUIRED: dict[str, tuple[str, ...]] = {}

#: How long the persistent child gets to answer one request. It runs a whole
#: tool, so it is generous; a request the child runs out of is one it made no
#: answer to, and the caller then falls back or keeps its own result.
_CURRENT_CODE_TIMEOUT_S = 120.0


def _import_root() -> Path:
    """The sys.path root that supplied this imported package."""
    return Path(__file__).resolve().parent.parent


def _moved_checkout_state() -> served_code.MovedCheckout:
    """This image's moved-checkout verdict, from the decision's one owner."""

    return served_code.moved_checkout(
        root=_import_root(), running_stamp=_SERVER_CODE_STAMP
    )


def _failed_result(result: Any) -> Mapping[str, Any] | None:
    """The failed tool result, when the tool returned one rather than raising."""

    if isinstance(result, Mapping) and result.get("ok") is False:
        return result
    return None


#: The error types a running image raises when a configuration or a schema has
#: moved past the classes it loaded at start. Only a value led by one of these
#: is the defect this guard answers on the current code; a failure of the
#: call's own, whatever its text happens to contain, is the caller's answer.
_SCHEMA_ERROR_NAMES = ("ValidationError", "FlightConfigError", "SchemaError")

#: The answer fields that carry a sub-computation's exception beside a
#: successful result rather than the call's own outcome. An error in a field
#: outside this list is part of the caller's answer and is never re-run, so an
#: unrelated failure reaching here is not re-read as this guard's case.
_EMBEDDED_FAILURE_FIELDS = ("review_owed_error",)


def _embedded_schema_failure(result: Any) -> Mapping[str, Any] | None:
    """The schema failure a successful answer carries in a field beside it.

    A write can succeed and still report an answer it could not compute: an
    ``edit_plan`` answer names in ``review_owed_error`` why the review
    predicate could not answer it, and a config the running image's classes
    cannot validate lands there rather than escaping after the write. Such an
    answer is read as a failure, because it is one — the current code would
    give the answer the image could not. The field must be one of
    ``_EMBEDDED_FAILURE_FIELDS`` and its value must lead with a schema error
    type, so an error of any other kind, or an error in any other field, is the
    call's own result and stands rather than being re-run.
    """

    if not isinstance(result, Mapping):
        return None
    for key in _EMBEDDED_FAILURE_FIELDS:
        value = result.get(key)
        if not isinstance(value, str) or not value:
            continue
        leading = value.split(":", 1)[0].rsplit(".", 1)[-1].strip()
        if leading not in _SCHEMA_ERROR_NAMES:
            continue
        return {
            "ok": False,
            "error": leading,
            "detail": value,
            "field": key,
        }
    return None


def _probe_signature_changed(name: str, probe: Mapping[str, Any]) -> bool:
    """Whether the child's probe reports different parameters for ``name``.

    A probe that names no parameters for the tool reports nothing about it — the
    moved code may not serve it at all — and only a list that disagrees with the
    registered one is a signature change. This is what detects a tool whose
    parameters moved: no in-process answer can stand for it, because the client
    holds the schema it connected with.
    """

    registered = _REGISTERED_TOOL_PARAMS.get(name)
    if registered is None:
        return False
    params = probe.get("params")
    if not isinstance(params, Mapping):
        return False
    reported = params.get(name)
    if not isinstance(reported, list) or not reported:
        return False
    return tuple(sorted(str(item) for item in reported)) != tuple(sorted(registered))


def _registered_probe_payload() -> dict[str, dict[str, bool]]:
    """This image's registered tools, each parameter with whether it is required.

    Sent with the readiness probe so the child, which holds the tree's current
    rule, decides whether a change is compatible. A later change to that rule
    then reaches every running server without one.
    """

    return {
        name: {
            param: param in _REGISTERED_TOOL_REQUIRED.get(name, ()) for param in params
        }
        for name, params in _REGISTERED_TOOL_PARAMS.items()
    }


def _probe_incompatible(name: str, probe: Mapping[str, Any]) -> bool:
    """Whether the child reports a change a reconnect is owed for.

    The child's verdict governs whenever the probe carries one: it holds the
    tree's current rule, so a change there is answered without the parent
    re-deciding. A probe with no verdict — one from a server started before the
    verdict existed — falls back to comparing the parameter names, which treats
    any difference, an added parameter included, as a refusal.
    """
    verdicts = probe.get("compatible")
    if isinstance(verdicts, Mapping) and name in verdicts:
        return not verdicts[name]
    return _probe_signature_changed(name, probe)


def _schema_note(name: str, probe: Mapping[str, Any]) -> str | None:
    """The parameters the current code accepts that this client cannot send.

    A compatible change still leaves the client holding a schema that predates
    it, so the parameters it cannot name until it reconnects are reported with
    the answer. None when every parameter the current code takes is one the
    client already holds.
    """
    registered = set(_REGISTERED_TOOL_PARAMS.get(name) or ())
    current = probe.get("params")
    if not isinstance(current, Mapping):
        return None
    accepted = current.get(name)
    if not isinstance(accepted, list):
        return None
    extra = sorted(str(item) for item in accepted if str(item) not in registered)
    if not extra:
        return None
    return (
        "the current code also accepts "
        + ", ".join(extra)
        + "; this client cannot send them until it reconnects."
    )


#: The code of the refusal this guard composes, and of no tool's own answer.
_STALE_CODE_ERROR = "stale_server_code"

#: The code a routed write gets when the current code did not answer it in time.
WRITE_MAY_HAVE_LANDED_ERROR = "write_may_have_landed"

#: The field an answer carries when the tree's current code served it.
SERVED_BY_CODE_STAMP = "served_by_code_stamp"


def _is_routed_write(name: str, kwargs: Mapping[str, Any]) -> bool:
    """Whether this call changes state, so it is never re-run on the image.

    A write already sent to the current code, which made no answer, may have
    landed there. Running it again on the image would double it, so such a call
    is answered with the timeout instead.
    """

    if name == "edit_plan":
        return True
    return name == "crew" and bool(kwargs.get("action"))


def _reread_hint(name: str, kwargs: Mapping[str, Any]) -> str:
    """The read a caller makes to learn whether a timed-out write landed."""

    project = kwargs.get("project")
    slug = kwargs.get("slug")
    if name == "edit_plan" and project and slug:
        return f"read_plan(project={str(project)!r}, slug={str(slug)!r})"
    if name == "crew":
        return f"crew(view={str(kwargs.get('view') or 'summary')!r})"
    return f"{name} read"


def _current_code_answer(child: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The answer the child made, when it made one that is not a refusal.

    A refusal is never the current code's answer: it tells the caller to
    reconnect, which is the decision this guard owns and a child must not make.
    A child that answers with one is read as having answered nothing, so the
    caller keeps the failure it already has rather than a remedy aimed at it.
    Neither is a failure the child raised before it reached the tool — the moved
    code serves no such tool, or the child died on the way — because that answer
    belongs to no code the caller could retry on, and returning it marked with
    the tree's stamp would credit the current code with a call it never ran.
    """

    if child.get("reached") is not True:
        return None
    answer = child.get("answer")
    if not isinstance(answer, Mapping):
        return None
    if answer.get("error") == _STALE_CODE_ERROR:
        return None
    return answer


def _stale_code_response(
    original_error: str | None, *, tool: str | None = None
) -> dict[str, Any] | None:
    """The reconnect refusal for a call the current code will not take over.

    ``None`` means the failure is not the stale image's: either the code is the
    image this process started with, or the tree cannot be trusted — a tracked
    file differs from ``HEAD``, or the tree does not import — and the original
    failure stands. ``tool`` names a tool whose parameters changed, for which no
    in-process answer can stand and a reconnect is owed.
    """

    state = _moved_checkout_state()
    if not state.may_load:
        return None
    started = _SERVER_STARTED_AT.isoformat()
    change = (
        f"tool {tool} changed its parameters" if tool is not None else "changed on disk"
    )
    response: dict[str, Any] = {
        "ok": False,
        "error": _STALE_CODE_ERROR,
        "detail": (
            f"this reckon MCP server started {started}; the code it imported has "
            f"changed on disk since then (code stamp {state.running_stamp[:12]} to "
            f"{state.disk_stamp[:12]}), so it no longer matches the tree's current "
            f"code. "
            f"{'The ' + change + ', which this session cannot cover; ' if tool else 'This call failed on the current code too; '}"
            f"{_RECONNECT_REMEDY}."
        ),
        "server_started_at": started,
        "code_stamp_at_start": state.running_stamp,
        "code_stamp_now": state.disk_stamp,
        "reconnect": _RECONNECT_REMEDY,
    }
    if tool is not None:
        response["tool"] = tool
    if original_error is not None:
        response["original_error"] = original_error
    return response


def _unanswered_on_current_code(
    failure: Mapping[str, Any], state: served_code.MovedCheckout
) -> dict[str, Any]:
    """The call's own result, marked with the current code's failure to answer.

    The current code did not run: its child was still cold, or made no answer
    within its bound. The failed call therefore keeps its own error code and
    detail — which is what the caller retries on — and gains the two stamps and
    a note, rather than a reconnect refusal, which is for a call the current
    code will not take over.
    """

    return {
        **failure,
        "code_stamp_at_start": state.running_stamp,
        "code_stamp_now": state.disk_stamp,
        "current_code_note": (
            "the current code did not answer this call within its bound; this "
            "call's own result stands."
        ),
    }


def _raised_under_the_current_code(exc: BaseException) -> dict[str, Any] | None:
    """The refusal a call gets when it raised before the current code ran it.

    A raised failure carries no error code and no stamps of its own, so a
    caller sees a crash where a returned failure would have told it the code
    had moved and what to do about it. The answer is the refusal the guard
    already builds for a failure the current code did not take over, with the
    exception that was raised added as ``original_error``.

    ``None`` means there is no such refusal to give: the tree's state is read
    again inside that refusal, and a tree that no longer loads — moved between
    this guard's own read and this one, or untrusted — leaves the raise as the
    call's own failure. An answer built from a refusal that was not made would
    be a caller's failure replaced by nothing at all.
    """

    reason = f"{type(exc).__name__}: {exc}"
    return _stale_code_response(reason)


def _write_may_have_landed(
    state: served_code.MovedCheckout, name: str, kwargs: Mapping[str, Any]
) -> dict[str, Any]:
    """The timeout a routed write gets when the current code did not answer it."""

    return {
        "ok": False,
        "error": WRITE_MAY_HAVE_LANDED_ERROR,
        "detail": (
            "the current code did not answer this write within its bound, so it "
            f"may have landed. Re-read with {_reread_hint(name, kwargs)} before "
            "retrying."
        ),
        "code_stamp_at_start": state.running_stamp,
        "code_stamp_now": state.disk_stamp,
    }


def _served_on_current_code(
    answer: Mapping[str, Any], stamp: str, *, schema_note: str | None = None
) -> dict[str, Any]:
    """Mark an answer as the current code's, naming the stamp that served it.

    A compatible signature change adds ``schema_note``, which names any
    parameter the current code accepts that this client cannot send until it
    reconnects. The answer is still served, because every call the client can
    make is one the current code takes.
    """

    marked = {**answer, SERVED_BY_CODE_STAMP: stamp}
    if schema_note:
        marked["schema_note"] = schema_note
    return marked


#: The one persistent child per code stamp behind this guard. It is started when
#: the guard first sees the stamp move and reused for every routed call until
#: the stamp moves again, so a session pays one import per commit rather than
#: one per call.
_CURRENT_CODE_HOLDER: dict[str, served_code.CurrentCodeServer] = {}
_CURRENT_CODE_SERVER_LOCK = threading.Lock()


def _current_code_server() -> served_code.CurrentCodeServer:
    """The persistent child server, started on first use."""

    with _CURRENT_CODE_SERVER_LOCK:
        server = _CURRENT_CODE_HOLDER.get("server")
        if server is None:
            server = served_code.CurrentCodeServer(_import_root())
            _CURRENT_CODE_HOLDER["server"] = server
        return server


def _answer_from_child(
    state: served_code.MovedCheckout,
    server: served_code.CurrentCodeServer | None,
    probe: Mapping[str, Any] | None,
    name: str,
    kwargs: Mapping[str, Any],
) -> dict[str, Any] | None:
    """The current code's answer to a failed call, or None when it made none."""

    if server is None or probe is None:
        return None
    routed = server.run(state.disk_stamp, name, kwargs)
    answer = _current_code_answer(routed) if routed is not None else None
    if answer is None:
        return None
    return _served_on_current_code(
        answer, state.disk_stamp, schema_note=_schema_note(name, probe)
    )


def _refuse_when_stale(tool: Callable[..., Any], *, name: str) -> Callable[..., Any]:
    """Wrap one registered tool so it answers on the current code once it moves.

    The stamp is computed per call, and on a moved, trusted tree the guard
    starts its one persistent child and asks it for a readiness probe. Until
    that probe answers the child is cold and the running image serves every
    call, so a cold child never makes a caller wait; a call that fails while
    it is cold keeps its own result, marked with the two stamps, rather than
    becoming a reconnect, and one that raises while the child is cold carries
    the same stamps with the reconnect remedy rather than a raw error. Only a
    raise the image answers for is that refusal: once the child is warm it
    answers every call of every tool, writes included, so a call that would
    have succeeded on the stale image runs on the current code like one that
    failed, and a warm-child read that fell back to the image and raised keeps
    that failure as its own. A read the child does not answer falls back to the
    image; a write never does, because it may have landed, and its timeout
    names the re-read to make first. A failure embedded in an otherwise
    successful answer is answered on the current code like a failed one where
    the field is one of ``_EMBEDDED_FAILURE_FIELDS`` and its value leads with a
    name in ``_SCHEMA_ERROR_NAMES``. The child's verdict decides whether a
    changed signature is compatible — an added optional parameter is served
    with a ``schema_note``, and only a change the client's calls cannot survive
    is refused, with a reconnect as its remedy.
    """
    signature = getattr(tool, "__signature__", None)

    async def guarded(**kwargs: Any) -> Any:
        state = _moved_checkout_state()
        server = _current_code_server() if state.may_load else None
        probe = (
            server.warm(state.disk_stamp, _registered_probe_payload())
            if server is not None
            else None
        )
        if probe is not None:
            if _probe_incompatible(name, probe):
                refusal = _stale_code_response(None, tool=name)
                if refusal is not None:
                    return refusal
            else:
                answer = _answer_from_child(state, server, probe, name, kwargs)
                if answer is not None:
                    return answer
                if _is_routed_write(name, kwargs):
                    return _write_may_have_landed(state, name, kwargs)

        try:
            result = await tool(**kwargs)
        except Exception as exc:
            refusal = (
                _raised_under_the_current_code(exc)
                if probe is None and server is not None
                else None
            )
            if refusal is None:
                raise
            return refusal
        failure = _failed_result(result)
        if failure is None:
            failure = _embedded_schema_failure(result)
        if failure is not None and state.may_load:
            return _unanswered_on_current_code(failure, state)
        return result

    guarded.__qualname__ = tool.__qualname__
    guarded.__doc__ = tool.__doc__
    guarded.__module__ = tool.__module__
    guarded.__signature__ = signature  # type: ignore[attr-defined]
    #: The tool this guard wraps, so the child that runs a call on the current
    #: code runs the tool rather than a second copy of the stale decision.
    guarded._stale_guard_inner = tool  # type: ignore[attr-defined]
    return guarded


# ── Server instance ────────────────────────────────────────────────────────

if _HAS_MCP and FastMCP is not None:
    mcp = FastMCP(
        "reckon",
        instructions=(
            "Read and write reckon plan state. "
            "Always call reckon.read_plan first to get the current version "
            "before edit_plan — writes are rejected if "
            "expected_version doesn't match the current plan version. Use "
            "roadmap before execution or relationship/sprint changes."
        ),
    )
else:
    mcp = None  # type: ignore[assignment]


# ── Tool definitions ───────────────────────────────────────────────────────


def _read_plan(
    project: str | None = None,
    slug: str | None = None,
    with_schema: bool = False,
    checkout_path: str | None = None,
    status: str | None = None,
    doc_type: str | None = None,
    sprint: str | None = None,
    milestone: str | None = None,
    owner: str | None = None,
    search: str | None = None,
    limit: int | None = None,
    include_followups: bool = True,
    include_questions: bool = True,
    resource: dict[str, Any] | None = None,
    view: str | None = None,
    section: str | None = None,
    cursor: str | None = None,
    include_prompts: bool = False,
    with_deps: bool = True,
) -> dict[str, Any]:
    """Read plan state — the single read entrypoint (folds the read tools in).

    Three modes (all additive — the original (project, slug) shape is unchanged):

      read_plan(project, slug)
          → { project, slug, version, data } — one plan's parsed state, or the
            index/project JSON envelope data for those special slugs.

    read_plan(project, slug, with_schema=True)
          → the above PLUS "schema" (the published JSON Schema), a compact
            dos/don'ts note, and an op-vocabulary summary — the context injector
            an agent reads before calling edit_plan.

      read_plan(resource={project, type, id[, archived]}[, view=...])
          → a progressive typed response. ``summary`` is the default and keeps
            identity, version, human state, blockers/open decisions, and the next
            action compact. ``detail`` adds current metadata and unresolved
            workflow, ``history`` paginates prior workflow, ``version`` returns
            only typed identity and the concurrency token, ``raw`` returns the
            lossless storage state, ``section`` returns one authored h2 section
            for a plan, or the whole composed text of a cumulative evidence
            record (a ``section`` argument on a record is refused with
            ``section_not_applicable``), and ``schema`` describes the response
            plus the selected resource's storage schema. Full followup
            prompts require ``view="detail", include_prompts=True``.

      read_plan(project)                 [slug omitted/None]
          → DISCOVERY: { project, plans, followups, questions, sprints,
            milestones, active_sprint_id, tag_inventory, summary } — folds
            list_plans / list_followups / list_questions / list_sprints into one call.
            Optional filters: status, doc_type, sprint, milestone, owner,
            search, limit. ``include_followups`` / ``include_questions`` trim
            payload size without losing the plan inventory.

      read_plan()  or  read_plan("*")    [project omitted/"*"]
          → { projects: [...] } — folds list_projects.

    ``with_deps`` false skips resolving the plan's depends-on and section refs.
    The views that serve no dependency row set it false, so such a read parses
    its own document and never reaches the project metadata index.

    Multi-worktree (``checkout_path``):
      When an agent runs inside a git worktree (a separate checkout of the same
      repo whose ``docs/`` tree differs from the registered MAIN checkout), pass
      ``checkout_path`` = the absolute path to that checkout's repo root (the
      directory containing ``docs/``). Reads then use ``<checkout_path>/docs``
      for plan HTML and ``<checkout_path>/docs/state/<project>/`` for
      index/project config — including discovery mode and audit-adjacent rollups.
      Omit it (the default) to read the mounts-registered MAIN checkout.
    """
    # A read made from inside a crew run belongs to that run's own worktree.
    # With no explicit checkout_path, a read of the run's own project resolves
    # there, so the worker reads its base revision rather than the coordinator's
    # live copy. Reads of other projects, and callers with no run, are unchanged.
    if checkout_path is None:
        checkout_path = _run_scoped_read_root(project)

    if resource is not None or view is not None:
        return _read_plan_view(
            project=project,
            slug=slug,
            checkout_path=checkout_path,
            doc_type=doc_type,
            resource=resource,
            view=view,
            section=section,
            cursor=cursor,
            limit=limit,
            include_prompts=include_prompts,
            status=status,
            sprint=sprint,
            milestone=milestone,
            owner=owner,
            search=search,
            include_followups=include_followups,
            include_questions=include_questions,
        )

    # ── projects-list mode ──
    if project is None or project == "*":
        return _list_projects()

    # ── discovery mode (no slug) ──
    if slug is None:
        try:
            discovered = _discover_project(project, checkout_path)
        except ProjectStateError as exc:
            return {
                "ok": False,
                "error": "project_state_error",
                "project": project,
                "detail": str(exc),
            }
        inventory = [_inventory_row(item) for item in discovered.get("inventory", [])]
        if search:
            inventory = [
                {
                    **item,
                    "body_text": authored_plan_text(
                        _plan_html_text(
                            project,
                            str(item.get("slug") or ""),
                            checkout_path,
                            str(item.get("type") or "plan"),
                        )
                    ),
                }
                if item.get("type") == "plan"
                else item
                for item in inventory
            ]
        plans = _filter_inventory(
            inventory,
            status=status,
            doc_type=doc_type,
            sprint=sprint,
            milestone=milestone,
            owner=owner,
            search=search,
            limit=limit,
        )
        for plan in plans:
            plan.pop("body_text", None)
        selected_slugs = {plan.get("slug") for plan in plans if plan.get("slug")}
        followups_all = list_followups_across(
            project, unresolved_only=True, root=checkout_path
        )
        questions_all = list_questions_across(
            project, unresolved_only=True, root=checkout_path
        )
        followups = [f for f in followups_all if f.get("plan_slug") in selected_slugs]
        questions = [q for q in questions_all if q.get("plan_slug") in selected_slugs]
        index_data, _ = read_plan(project, "index", checkout_path)
        active_sprint_id = index_data.get("active_sprint_id")
        if not active_sprint_id:
            active = next(
                (
                    item.get("id")
                    for item in discovered.get("sprints", [])
                    if isinstance(item, dict) and item.get("status") == "active"
                ),
                None,
            )
            active_sprint_id = active
        return {
            "project": project,
            "plans": plans,
            "followups": followups if include_followups else [],
            "questions": questions if include_questions else [],
            "sprints": discovered.get("sprints", []),
            "milestones": discovered.get("milestones", []),
            "blockers": discovered.get("blockers", []),
            "timeline": discovered.get("timeline", []),
            "active_sprint_id": active_sprint_id,
            "source_format": discovered.get("source_format", "legacy-index"),
            "resource_versions": discovered.get("resource_versions", {}),
            "tag_inventory": _tag_inventory(inventory),
            "summary": _discovery_summary(
                project,
                plans,
                followups,
                questions,
                sprints=list(discovered.get("sprints") or []),
                all_plans={
                    str(item.get("slug")): item
                    for item in inventory
                    if item.get("slug")
                },
                docs_dir=_docs_dir_for_project(project, checkout_path),
            ),
        }

    # ── single-plan mode (original shape) ──
    try:
        if doc_type is None:
            data, version = read_plan(project, slug, checkout_path)
        else:
            data, version = read_plan(
                project, slug, checkout_path, artifact_type=doc_type
            )
    except ProjectStateError as exc:
        return {
            "ok": False,
            "error": "project_state_error",
            "project": project,
            "slug": slug,
            "doc_type": doc_type,
            "detail": str(exc),
        }
    if data and canonical_type(data.get("type")) == "plan":
        # The standalone declaration is authored markup the state engine
        # leaves untouched, so it is read from its own header: a plan
        # that declares itself standalone round-trips its reason through read.
        reason = standalone_reason(
            _plan_html_text(project, slug, checkout_path, doc_type)
        )
        if reason:
            data["standalone"] = reason

    if slug in ("index", "project") and doc_type is None:
        index_warnings: list[str] = []
        normalised_sprints: list[Any] = []
        for sprint_record in data.get("sprints", []):
            if not isinstance(sprint_record, dict):
                normalised_sprints.append(sprint_record)
                continue
            sprint_copy = dict(sprint_record)
            normalised_items: list[Any] = []
            for item in sprint_record.get("items", []):
                if not isinstance(item, dict):
                    normalised_items.append(item)
                    continue
                mapped, warnings = map_legacy_capabilities(
                    item,
                    context=(
                        f"sprint {sprint_record.get('id') or '<no-id>'} "
                        f"item {item.get('slug') or '<no-slug>'}"
                    ),
                )
                normalised_items.append(mapped)
                index_warnings.extend(warnings)
            sprint_copy["items"] = normalised_items
            normalised_sprints.append(sprint_copy)
        data = {**data, "sprints": normalised_sprints}
        if index_warnings:
            data["compatibility_warnings"] = index_warnings
    result: dict[str, Any] = {
        "project": project,
        "slug": slug,
        "version": version,
        "data": data,
    }
    # A view that serves no dependency row pays nothing for them: resolving a
    # ref reaches the project metadata index, which builds the whole project
    # for a read that answers one field.
    deps = data.get("depends_on") if with_deps and isinstance(data, dict) else None
    # One referenced-plan index shared by the whole-plan and the section-scoped
    # refs, so a plan named by both is indexed once for the read.
    state_cache: dict[Any, dict[str, dict[str, Any]]] = {}
    if deps:
        result["deps"] = [
            _resolve_plan_ref(ref, project, checkout_path, state_cache) for ref in deps
        ]
    if with_deps and data and canonical_type(data.get("type")) == "plan":
        # Section-scoped refs resolve through the same read, so a caller sees
        # the waiting section beside the whole-plan dependencies it already had.
        section_rows = _section_dependency_rows(
            _plan_html_text(project, slug, checkout_path, doc_type),
            project,
            checkout_path,
            state_cache,
        )
        if section_rows:
            result["deps"] = [*result.get("deps", []), *section_rows]
    if with_schema:
        result["schema"] = gen_json_schema()
        result["dos_donts"] = _DOS_DONTS
        result["op_vocab"] = _OP_VOCAB
    return result


def _read_plan_tool(
    project: str | None = None,
    slug: str | None = None,
    with_schema: bool = False,
    checkout_path: str | None = None,
    status: str | None = None,
    doc_type: str | None = None,
    sprint: str | None = None,
    milestone: str | None = None,
    owner: str | None = None,
    search: str | None = None,
    limit: int | None = None,
    include_followups: bool = True,
    include_questions: bool = True,
    resource: dict[str, Any] | None = None,
    view: str | None = None,
    section: str | None = None,
    cursor: str | None = None,
    include_prompts: bool = False,
) -> dict[str, Any]:
    """Return a transport-bounded plan or project read by default.

    ``view`` names the response shape for a typed resource read: ``'summary'``
    (the default), ``'detail'``, ``'history'``, ``'version'``, ``'raw'``,
    ``'schema'``, ``'section'`` and ``'why'``. For a plan, ``view='section'`` returns one
    authored section selected by its ``section`` argument — the id carried on
    its h2 or on the ``<section>`` element wrapping it — and refuses with
    ``section_not_found`` when that id is absent, listing the available
    section identities. A cumulative
    evidence record is served whole rather than section by section: it returns
    the record's composed text, or the record's own bytes with a warning on the
    response when composition failed, and a ``section`` argument on a record is
    refused with ``section_not_applicable``. Request ``view='raw'`` explicitly
    for the lossless storage response. The explicit legacy schema injector
    remains unchanged for callers using ``with_schema``.

    ``view='why'`` explains one ref — a plan or one of its sections — in one
    call: what it is and its own state, what it waits on and, transitively,
    what each of those waits on, what waits on it, the runs and sessions
    working on it now with the paths they hold, and its last five events. A ref
    that does not resolve is refused with the nearest refs that do.
    """

    selected_view = view
    # The read's own normaliser decides this, so a view the read serves is not
    # refused from the argument ahead of it and the accepted set is one fact.
    # The why view composes its answer in ``reckon.why_view``, so it is named
    # beside the normaliser rather than refused by it ahead of the read that
    # serves it.
    if _is_why_view(view):
        selected_view = WHY_VIEW
    else:
        try:
            normalize_view(view)
        except ViewRequestError as error:
            return _view_refusal(error, _argument_selector(project, slug, doc_type))
    if view is None and not with_schema and project not in (None, "*"):
        selected_view = "summary"
    return _read_plan(
        project=project,
        slug=slug,
        with_schema=with_schema,
        checkout_path=checkout_path,
        status=status,
        doc_type=doc_type,
        sprint=sprint,
        milestone=milestone,
        owner=owner,
        search=search,
        limit=limit,
        include_followups=include_followups,
        include_questions=include_questions,
        resource=resource,
        view=selected_view,
        section=section,
        cursor=cursor,
        include_prompts=include_prompts,
    )


def _read_archived_resource(
    project: str,
    slug: str,
    doc_type: str,
    checkout_path: str | None,
) -> tuple[dict[str, Any], int]:
    """Read exactly one archived typed artifact without live-resource ambiguity."""

    docs_dir = _docs_dir_for_project(project, checkout_path)
    if docs_dir is None:
        return {}, 0
    key = (canonical_type(doc_type), slug, True)
    resource = resource_map(
        docs_dir, project, include_archived=True, ignore_invalid=True
    ).get(key)
    if resource is None:
        return {}, 0
    data = _plan_html.read_state(
        resource.path.read_text(encoding="utf-8", errors="replace")
    )
    return data, int(data.get("version", 0) or 0)


def _typed_resource_for_selector(docs_dir: Path, selector: Any) -> Any:
    """Return the resource a typed selector names, without walking the corpus.

    The provenance of a typed read is the selected document's own path, so the
    read resolves that one document at its canonical location rather than
    building the project's whole resource map to pick one entry out of it. A
    slug the canonical path cannot settle — a live and an archived document
    sharing it — falls back to the map, which owns the duplicate's collision
    rule, so the answer matches the scan for a duplicated slug.
    """

    try:
        resource = resolve_resource(
            docs_dir,
            selector.project,
            selector.id,
            selector.type,
            include_archived=selector.archived,
        )
    except ResourceCollision:
        resource = None
    if resource is None:
        resource = resource_map(
            docs_dir,
            selector.project,
            include_archived=True,
            ignore_invalid=True,
        ).get((selector.type, selector.id, selector.archived))
    return resource


def _typed_resource_provenance(
    selector: Any,
    checkout_path: str | None,
    composed_content: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Return provenance for the canonical file selected by a typed read."""

    docs_dir = _docs_dir_for_project(selector.project, checkout_path)
    if docs_dir is None:
        raise FileNotFoundError(f"no docs dir for project {selector.project!r}")
    if selector.type in {"plan", "research", "evidence"}:
        resource = _typed_resource_for_selector(docs_dir, selector)
        if resource is None:
            raise FileNotFoundError(
                f"{selector.type} resource {selector.project}:{selector.id} was not found"
            )
        content_path = resource.path
    else:
        content_path = resource_path(
            docs_dir,
            selector.project,
            selector.type,
            selector.id,
        )
        if not content_path.is_file() and not _distributed(docs_dir):
            # Only a project whose aggregate is still canonical may cite it as
            # provenance. In distributed mode that file is superseded, and
            # naming it as the source of a typed resource attributes live state
            # to a record frozen at migration.
            content_path = legacy_index_path(docs_dir, selector.project)
        if not content_path.is_file() and checkout_path is None:
            content_path = state_path(selector.project, "index")
    if not content_path.is_file() and composed_content is not None:
        return composed_provenance(docs_dir.parent, composed_content)
    return content_provenance(docs_dir.parent, content_path)


def _typed_resource_text(
    selector: ResourceSelector,
    checkout_path: str | None,
) -> str:
    """Read the exact live or archived typed artifact selected by a view.

    A cumulative evidence record reads composed — its own bytes followed by the
    fragments of the plan it documents — so a caller of the text path sees the
    anchors a fragment carries. Any other document, and a record whose ledger
    cannot be read, reads as its own bytes.
    """

    text, _warning = _typed_resource_text_and_warning(selector, checkout_path)
    return text


def _typed_resource_text_and_warning(
    selector: ResourceSelector,
    checkout_path: str | None,
) -> tuple[str, str | None]:
    """Read the selected artifact, naming a composition fallback it took.

    Returns the text and, when a record could not be composed and its own bytes
    were read instead, a warning naming the record and the failure. The warning
    is also logged, so an uncomposed read is observable rather than silent: a
    record whose fragments are hidden by a read failure otherwise reads exactly
    like one that has none. ``None`` means the read is the healthy one.
    """

    from reckon.evidence import (
        EvidenceSynthesisError,
        compose_landed_record,
        evidence_record_plan,
    )

    docs_dir = _docs_dir_for_project(selector.project, checkout_path)
    if docs_dir is None or selector.type not in {"plan", "research", "evidence"}:
        return "", None
    resource = resource_map(
        docs_dir,
        selector.project,
        include_archived=True,
        ignore_invalid=True,
    ).get((selector.type, selector.id, selector.archived))
    if resource is None:
        return "", None
    plan = evidence_record_plan(resource.path)
    if plan is not None:
        try:
            composed = compose_landed_record(
                resource.path, plan, project=selector.project
            ).decode("utf-8", errors="replace")
        except (OSError, EvidenceSynthesisError) as exc:
            # An unreadable ledger suppresses composition, not the record's own
            # bytes — but the gap must be visible, so it is logged and returned.
            warning = f"evidence record {resource.path.name} read uncomposed: {exc}"
            _LOGGER.warning("%s", warning)
            return _read_resource_bytes(resource.path), warning
        return composed, None
    return _read_resource_bytes(resource.path), None


def _read_resource_bytes(path: Path) -> str:
    """Return a document's own text, or ``""`` when it cannot be read."""

    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _append_read_warning(result: dict[str, Any], warning: str | None) -> dict[str, Any]:
    """Attach a read fallback warning to a response's ``warnings`` list."""

    if warning:
        result["warnings"] = [*(result.get("warnings") or []), warning]
    return result


def _distributed(docs_dir: Path) -> bool:
    """Report whether a docs tree's typed resources are the canonical store."""
    from reckon.project_state import ProjectStateError, project_state_mode

    try:
        return project_state_mode(docs_dir).format == "distributed"
    except ProjectStateError:
        return False


def _read_legacy_project_resource(
    project: str,
    resource_type: str,
    resource_id: str,
    checkout_path: str | None,
) -> tuple[dict[str, Any], int]:
    """Project one named resource from a canonical legacy aggregate index."""

    legacy = _read_plan(
        project=project,
        slug="index",
        checkout_path=checkout_path,
    )
    if legacy.get("ok") is False:
        return {}, 0
    aggregate = legacy.get("data") or {}
    version = int(legacy.get("version", 0) or 0)
    data: dict[str, Any] = {}
    collection = {
        "sprint": "sprints",
        "milestone": "milestones",
        "blocker": "blockers",
    }.get(resource_type)
    if collection is not None:
        data = next(
            (
                dict(item)
                for item in aggregate.get(collection) or []
                if isinstance(item, dict) and item.get("id") == resource_id
            ),
            {},
        )
    elif resource_type == "timeline" and resource_id == "timeline":
        data = {
            "id": "timeline",
            "events": list(aggregate.get("timeline") or []),
        }
    elif resource_type == "project" and resource_id == "project":
        rows = aggregate.get("projects") or []
        data = (
            dict(rows[0])
            if rows and isinstance(rows[0], dict)
            else {"project": project}
        )
        data.setdefault("project", project)
    if data:
        data["type"] = resource_type
        data["version"] = version
        data["compatibility_warnings"] = [
            (
                "Projected from the legacy aggregate index; named writes require "
                "the legacy index path until distributed activation."
            )
        ]
    return data, version


def _require_section_resource(
    selected_view: str,
    resource: dict[str, Any] | None,
    slug: str | None,
) -> None:
    """Refuse a section view that has no single plan identity to select from."""

    if selected_view == "section" and resource is None and slug is None:
        raise ViewRequestError(
            "section_resource_required",
            "view='section' requires one selected plan resource.",
            "Pass project and slug, or a typed plan resource selector.",
        )


def _raise_view_request_error(code: str, detail: str) -> None:
    """Raise a typed read refusal outside the view's error-handling body."""
    raise ViewRequestError(code, detail)


#: The read_plan view that explains one ref: its state, its transitive waits,
#: what waits on it, the runs and sessions working on it, and its recent events.
WHY_VIEW = "why"


def _is_why_view(view: Any) -> bool:
    return str(view or "").strip().lower() == WHY_VIEW


def _served_why(
    project: str | None,
    slug: str | None,
    section: str | None,
    *,
    checkout_path: str | None,
    limit: int | None,
) -> dict[str, Any]:
    """Answer the why view from the owners that already hold each fact.

    The plan rows are the roadmap's own inventory rows, the waits are the
    roadmap's section edges, and the runs are its live-run partition, so the
    answer cannot disagree with the roadmap or the fleet surface about the same
    ref. The composition itself lives in ``reckon.why_view``.
    """

    from reckon.mcp_budget import serialised_characters, view_budget
    from reckon.why_view import WhyRefusalError, why_answer

    if not project or project == "*":
        return error_response(
            "invalid_resource",
            "The why view explains a ref inside one project.",
            hint="Name the project the ref belongs to.",
        )
    if not slug:
        return error_response(
            "invalid_resource",
            "The why view needs a ref to explain.",
            hint="read_plan(project, slug[, section], view='why')",
        )
    try:
        discovered = _discover_project(project, checkout_path)
        inventory = [_inventory_row(item) for item in discovered.get("inventory", [])]
        plan_data, _version = read_plan(project, slug, checkout_path)
        answer = why_answer(
            project,
            slug,
            section,
            inventory=inventory,
            docs_dir=_docs_dir_for_project(project, checkout_path),
            plan_data=plan_data,
            limit=limit,
        )
    except WhyRefusalError as refusal:
        return error_response(refusal.code, refusal.message, hint=refusal.hint)
    except ViewRequestError as error:
        return _view_refusal(error, _argument_selector(project, slug, None))
    except Exception as exc:  # noqa: BLE001 — tool errors must remain structured
        return error_response(
            "read_error",
            str(exc),
            hint="Inspect the ref and the project's mounts.",
        )
    budget = view_budget("read_plan", {"view": WHY_VIEW}) or 0
    return _fit_why(answer, budget, serialised_characters)


def _fit_why(
    answer: dict[str, Any],
    budget: int,
    serialised_characters: Any,
) -> dict[str, Any]:
    """Trim the answer's lists until it fits the view's size contract.

    The answer is built compactly, so this is the guard rather than the plan: a
    project with an unusually wide wait graph still answers inside the contract
    instead of being refused. Each pass shortens the longest list and names the
    trim, so a reader knows the answer is partial rather than complete.
    """

    keys = ("holds", "waits_on", "waited_on_by", "followups", "events")
    trimmed: dict[str, int] = {}
    while serialised_characters(answer) > budget:
        sizes = {key: len(answer.get(key) or []) for key in keys if answer.get(key)}
        if not sizes:
            break
        key = max(sizes, key=lambda name: sizes[name])
        rows = list(answer[key])
        rows.pop()
        answer[key] = rows
        trimmed[key] = trimmed.get(key, 0) + 1
    if trimmed:
        answer["trimmed"] = trimmed
    return answer


def _read_plan_view(
    *,
    project: str | None,
    slug: str | None,
    checkout_path: str | None,
    doc_type: str | None,
    resource: dict[str, Any] | None,
    view: str | None,
    section: str | None,
    cursor: str | None,
    limit: int | None,
    include_prompts: bool,
    status: str | None,
    sprint: str | None,
    milestone: str | None,
    owner: str | None,
    search: str | None,
    include_followups: bool,
    include_questions: bool,
) -> dict[str, Any]:
    """Route opt-in progressive reads without changing the legacy call path."""

    # The run scope reaches a typed read too: a resource may name its project
    # without a top-level project argument, so the read resolves the run's own
    # worktree from whichever project the call names.
    if checkout_path is None:
        reading = project
        if reading is None and isinstance(resource, Mapping):
            reading = resource.get("project")
        checkout_path = _run_scoped_read_root(
            reading if isinstance(reading, str) else None
        )

    if _is_why_view(view):
        return _served_why(
            project,
            slug,
            section,
            checkout_path=checkout_path,
            limit=limit,
        )

    selector: ResourceSelector | None = None
    try:
        selected_view = normalize_view(view)
        _require_section_resource(selected_view, resource, slug)
        if resource is not None:
            selector = normalize_selector(resource, fallback_project=project)
            if project not in (None, selector.project):
                _raise_view_request_error(
                    "invalid_resource",
                    "project and resource.project must name the same project.",
                )
        elif slug is None:
            if not project or project == "*":
                _raise_view_request_error(
                    "invalid_resource",
                    "A project is required for progressive discovery views.",
                )
            # The summary is the list-level read: it answers from the index.
            # A search reads the documents' bodies, and the other views ask
            # for derived state, so those keep the derived path.
            raw = (
                _index_project_summary(
                    project,
                    checkout_path,
                    status=status,
                    doc_type=doc_type,
                    sprint=sprint,
                    milestone=milestone,
                    owner=owner,
                    limit=None,
                )
                if selected_view == "summary" and search is None
                else _read_plan(
                    project=project,
                    checkout_path=checkout_path,
                    status=status,
                    doc_type=doc_type,
                    sprint=sprint,
                    milestone=milestone,
                    owner=owner,
                    search=search,
                    limit=None,
                    include_followups=include_followups,
                    include_questions=include_questions,
                )
            )
            discovery_selector = ResourceSelector(
                project=project,
                type="project",
                id="project",
            )
            return discovery_view(
                project,
                raw,
                view=selected_view,
                provenance=_typed_resource_provenance(
                    discovery_selector, checkout_path, raw
                ),
                cursor=cursor,
                limit=limit,
                include_prompts=include_prompts,
                storage_schema=storage_schema_for("project"),
                op_vocab=_OP_VOCAB,
                dos_donts=_DOS_DONTS,
            )
        else:
            if not project or project == "*":
                _raise_view_request_error(
                    "invalid_resource",
                    "A project is required for progressive resource views.",
                )
            inferred_type = doc_type or (
                "project" if slug in {"index", "project"} else "plan"
            )
            selector = normalize_selector(
                {
                    "project": project,
                    "type": inferred_type,
                    "id": "project" if slug == "index" else slug,
                    "archived": False,
                }
            )

        if selector.archived and selector.type not in {
            "plan",
            "research",
            "evidence",
        }:
            _raise_view_request_error(
                "invalid_resource",
                f"{selector.type} resources do not have archived typed identities.",
            )

        if selector.type == "project" and selected_view not in {"raw", "version"}:
            raw_discovery = (
                _index_project_summary(selector.project, checkout_path, limit=None)
                if selected_view == "summary"
                else _read_plan(
                    project=selector.project,
                    checkout_path=checkout_path,
                    limit=None,
                    include_followups=include_followups,
                    include_questions=include_questions,
                )
            )
            result = discovery_view(
                selector.project,
                raw_discovery,
                view=selected_view,
                provenance=_typed_resource_provenance(
                    selector, checkout_path, raw_discovery
                ),
                cursor=cursor,
                limit=limit,
                include_prompts=include_prompts,
                storage_schema=storage_schema_for("project"),
                op_vocab=_OP_VOCAB,
                dos_donts=_DOS_DONTS,
            )
            result["resource"] = selector.as_dict()
            return result

        # A sprint summary derives its own composition — the sprint list from the
        # project's state, hydrated against the list-level rows — rather than
        # every document in the project, so it is answered before the legacy
        # resource read that would scan the tree to find one sprint. The detail
        # view asks for per-document derived state and keeps the derived path.
        composed_sprint: dict[str, Any] | None = None
        if (
            selector.type == "sprint"
            and selected_view == "summary"
            and not selector.archived
        ):
            discovered = _index_discovery(selector.project, checkout_path)
            composed_sprint = next(
                (
                    item
                    for item in discovered.get("sprints", [])
                    if isinstance(item, dict) and item.get("id") == selector.id
                ),
                None,
            )

        if composed_sprint is not None:
            data = composed_sprint
            version = _aggregate_version(selector.project, checkout_path)
            deps: list[dict[str, Any]] = []
        elif selector.archived:
            data, version = _read_archived_resource(
                selector.project,
                selector.id,
                selector.type,
                checkout_path,
            )
            deps: list[dict[str, Any]] = []
        else:
            legacy = _read_plan(
                project=selector.project,
                slug=selector.id,
                checkout_path=checkout_path,
                doc_type=selector.type,
                with_deps=selected_view in {"summary", "detail"},
            )
            if legacy.get("ok") is False:
                detail = str(legacy.get("detail") or "")
                if (
                    selector.type
                    in {
                        "sprint",
                        "milestone",
                        "blocker",
                        "timeline",
                        "project",
                        "review",
                    }
                    and "distributed_resource_inactive" in detail
                ):
                    data, version = _read_legacy_project_resource(
                        selector.project,
                        selector.type,
                        selector.id,
                        checkout_path,
                    )
                    deps = []
                else:
                    return error_response(
                        legacy.get("error", "read_error"),
                        detail or "The resource could not be read.",
                        selector=selector,
                    )
            else:
                data = legacy.get("data") or {}
                version = int(legacy.get("version", 0) or 0)
                deps = list(legacy.get("deps") or [])

        if not data:
            return error_response(
                "not_found",
                (
                    f"{selector.type} resource {selector.project}:"
                    f"{selector.id} was not found."
                ),
                selector=selector,
                hint="Check the typed identity and archived flag.",
            )

        if selector.type == "sprint" and selected_view == "detail":
            discovered = _discover_project(selector.project, checkout_path)
            composed = next(
                (
                    item
                    for item in discovered.get("sprints", [])
                    if isinstance(item, dict) and item.get("id") == selector.id
                ),
                None,
            )
            if composed is not None:
                data = composed
        elif selector.type == "plan" and selected_view in {"summary", "detail"}:
            # The list-level rows a plan's holds are assembled from are the
            # project's inventory. Reading it is cheap once the persisted index
            # covers the project, and building it parses every covered document,
            # which a read about one plan must not pay. On a cold legacy store
            # the detail read therefore serves the plan and its refs alone and
            # carries no list-derived holds; the summary view is the read whose
            # subject is the project's inventory, and a distributed project's
            # blockers and sprints exist only in that composition, so both
            # assemble it either way.
            docs_dir = _docs_dir_for_project(selector.project, checkout_path)
            discovered = (
                _index_discovery(selector.project, checkout_path)
                if selected_view == "summary"
                or (docs_dir is not None and _distributed(docs_dir))
                or _persisted_index_holds_rows(selector.project, checkout_path)
                else {}
            )
            inventory_plan = next(
                (
                    item
                    for item in discovered.get("inventory", [])
                    if isinstance(item, dict)
                    and item.get("type", "plan") == "plan"
                    and item.get("slug") == selector.id
                ),
                None,
            )
            if inventory_plan is not None:
                data = {
                    **data,
                    _BLOCKER_STATE_KEY: _plan_blocker_state(
                        data,
                        deps=deps,
                        reported=inventory_plan.get("blocking") or [],
                        project=selector.project,
                        slug=selector.id,
                        sprints=discovered.get("sprints") or [],
                        checkout_path=checkout_path,
                    ),
                }

        html_text = None
        html_warning = None
        if selected_view == "section":
            html_text, html_warning = _typed_resource_text_and_warning(
                selector, checkout_path
            )
        result = resource_view(
            selector,
            version,
            data,
            view=selected_view,
            provenance=_typed_resource_provenance(selector, checkout_path),
            deps=deps,
            cursor=cursor,
            limit=limit,
            include_prompts=include_prompts,
            section=section,
            html_text=html_text,
            storage_schema=storage_schema_for(selector.type),
            op_vocab=_OP_VOCAB,
            dos_donts=_DOS_DONTS,
        )
        return _append_read_warning(result, html_warning)
    except ViewRequestError as exc:
        return error_response(
            exc.code,
            exc.message,
            selector=selector,
            hint=exc.hint,
        )
    except Exception as exc:  # noqa: BLE001 — tool errors must remain structured
        return error_response(
            "read_error",
            str(exc),
            selector=selector,
            hint="Inspect the typed identity and project-state audit.",
        )


def _plan_blocker_state(
    plan: Mapping[str, Any],
    *,
    deps: Iterable[Mapping[str, Any]],
    reported: Iterable[Any],
    project: str,
    slug: str,
    sprints: Iterable[Mapping[str, Any]],
    checkout_path: str | None,
) -> dict[str, Any]:
    """Assemble one plan's holds the way the roadmap assembles them.

    The resource summary answers "is this plan blocked, and by what" from the
    roadmap's own assembly rather than a second one of its own. A plan held by a
    plan-level open decision or by a plan-level path reads blocked through the
    roadmap and open through a narrower summary, and nothing compares them — so
    the summary passes the roadmap's arguments, resolved for this one plan: the
    row just read, the blockers the inventory reports for it, the dependency
    rows already resolved, its decision→section scoping, and whether a cleared
    hold's probe released it.
    """

    from reckon.lifecycle import unresolved_dependencies
    from reckon.roadmap import (
        _plan_decision_sections,
        plan_blocker_state,
        plans_released_by_cleared_blockers,
    )

    docs_dir = _docs_dir_for_project(project, checkout_path)
    return plan_blocker_state(
        plan,
        dependency_blockers=unresolved_dependencies(list(deps)),
        blockers=reported,
        sections_map=_plan_decision_sections(plan, docs_dir, project, slug),
        released=slug in plans_released_by_cleared_blockers(docs_dir, project, sprints),
    )


def _section_dependency_rows(
    html_text: str,
    owning_project: str,
    checkout_path: str | None = None,
    state_cache: dict[Any, dict[str, dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Resolve a plan's section-scoped refs, naming the section that waits.

    The mapping is authored markup the state engine leaves untouched, so it is
    read from the header the same way the standalone declaration is read.
    Each row carries the whole-plan row shape plus ``source_section``, so a
    caller can see which section of the owning plan holds the ref beside the
    target plan and section the ref resolves to.
    """

    rows: list[dict[str, Any]] = []
    for raw_section, raw_refs in (section_depends_on(html_text) or {}).items():
        waiting = str(raw_section or "").strip()
        if not is_section_identity(waiting):
            continue
        refs = [raw_refs] if isinstance(raw_refs, str) else raw_refs
        if not isinstance(refs, list):
            continue
        for ref in refs:
            row = _resolve_plan_ref(
                str(ref), owning_project, checkout_path, state_cache
            )
            row["source_section"] = waiting
            rows.append(row)
    return rows


def _persisted_index_holds_rows(project: str, checkout_path: str | None) -> bool:
    """Whether the project's persisted metadata index carries any rows.

    The list-level facts a one-plan read assembles its holds from are the
    index's. Asking whether the store is there costs one read of it; answering
    yes to a store that is not would parse every covered document to answer one
    plan's summary.
    """

    docs_dir = _docs_dir_for_project(project, checkout_path)
    if docs_dir is None:
        return False
    from reckon import metadata_index

    try:
        return bool(metadata_index.persisted_discovery_entries(docs_dir, project))
    except Exception:  # noqa: BLE001 — an unreadable store holds no answer
        return False


class _PersistedPlanStates(dict):
    """Slug-keyed plan states resolved one at a time from the persisted index.

    A referenced plan's row needs only what its parse carries — its status,
    impl, title, section declarations and followups — and the persisted
    metadata index holds that per covered document. Resolving a slug validates
    that one document's stored entry against its own file and parses nothing,
    whatever the project's size; a plan the store does not cover is parsed from
    its own document, so one ref costs at most one parse. Building the
    project's index instead would parse every covered document to answer a
    handful of refs, which is what a dependency-serving read exists to avoid.

    Each slug is resolved at most once per read, including a slug that
    resolves to nothing: the first lookup keeps the answer — the state in
    ``self``, an absence in ``self._absent`` — and ``state_cache`` shares one
    mapping across every ref a single read resolves. A slug that a live and an
    archived document share keeps the answer a full read takes, live first.

    The mapping itself holds only the plans that resolved to a state, so
    ``len``, ``in``, iteration and item access report what has been resolved
    and never claim a plan the store could not answer for.
    """

    def __init__(self, project: str, checkout_path: str | None) -> None:
        super().__init__()
        self._project = project
        self._checkout_path = checkout_path
        self._docs_dir = _docs_dir_for_project(project, checkout_path)
        self._entries: dict[str, dict] | None = None
        self._absent: set[str] = set()

    def _persisted_entries(self) -> dict[str, dict]:
        if self._entries is not None:
            return self._entries
        if self._docs_dir is None:
            self._entries = {}
            return self._entries
        from reckon import metadata_index

        self._entries = metadata_index.persisted_discovery_entries(
            self._docs_dir, self._project
        )
        return self._entries

    def get(self, slug: str, default: Any = None) -> dict[str, Any] | None:
        if slug in self:
            return dict.__getitem__(self, slug)
        if slug in self._absent:
            return default
        state = self._resolve(slug)
        if state is None:
            self._absent.add(slug)
            return default
        dict.__setitem__(self, slug, state)
        return state

    def _resolve(self, slug: str) -> dict[str, Any] | None:
        docs_dir = self._docs_dir
        if docs_dir is None:
            return None
        relative = self._relative_path(slug, docs_dir)
        if relative is not None:
            from reckon import metadata_index

            discovery = metadata_index.current_discovery(
                docs_dir,
                self._project,
                relative,
                self._persisted_entries().get(relative),
            )
            # A discovery entry pairs the file's meta record with its parsed
            # state; a ref's row is built from the state, so the meta half is
            # not what the lookup returns.
            state = discovery.get("state") if isinstance(discovery, Mapping) else None
            if isinstance(state, Mapping):
                return dict(state)
        # The store holds nothing current for this plan — no store at all, or
        # one written before the document existed — so this one document is
        # parsed rather than the project being indexed to answer it.
        return _parsed_plan_state(self._project, slug, self._checkout_path)

    def _relative_path(self, slug: str, docs_dir: Path) -> str | None:
        path = _resolve_html_file(self._project, slug, self._checkout_path)
        if path is None:
            return None
        try:
            return path.relative_to(docs_dir).as_posix()
        except ValueError:
            return None


def _indexed_plan_states(
    project: str, checkout_path: str | None
) -> dict[str, dict[str, Any]]:
    """Return a slug-keyed mapping of referenced plans, resolved on demand.

    A dependency-serving read needs the plans its refs name and no others, so
    the mapping answers each slug from the persisted index when it is asked
    for rather than indexing the whole project up front. A project with no
    docs dir answers empty, so every ref into it resolves as absent rather
    than raising.
    """

    if _docs_dir_for_project(project, checkout_path) is None:
        return {}
    return _PersistedPlanStates(project, checkout_path)


def _indexed_plan_state(
    project: str,
    slug: str,
    checkout_path: str | None,
    state_cache: dict[Any, dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any] | None:
    """Return one referenced plan's state from the persisted index.

    Never a full plan read: the store holds the parse a ref's row is built
    from, and ``state_cache`` shares one project's mapping across every ref a
    single read resolves, so each referenced plan is looked up at most once.
    """

    key = (project, checkout_path)
    states = state_cache.get(key) if state_cache is not None else None
    if states is None:
        states = _indexed_plan_states(project, checkout_path)
        if state_cache is not None:
            state_cache[key] = states
    state = states.get(slug)
    if state is None:
        # The store answers the plans it covers; one it cannot answer for — a
        # project whose stored index predates the file — is parsed once from
        # its own document rather than read in full, so the ref is never a
        # second full read and the answer still comes from one pass.
        state = _parsed_plan_state(project, slug, checkout_path)
        if state is not None:
            states[slug] = state
    return state


def _parsed_plan_state(
    project: str, slug: str, checkout_path: str | None
) -> dict[str, Any] | None:
    """Return one plan's parsed state from its own file, or ``None``."""

    path = _resolve_html_file(project, slug, checkout_path)
    if path is None or not path.is_file():
        return None
    try:
        return dict(_plan_html.read_state_file(path))
    except (OSError, ValueError):
        return None


def _resolve_plan_ref(
    ref: str,
    owning_project: str,
    checkout_path: str | None = None,
    state_cache: dict[Any, dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Resolve one link-list ref (``[project:]slug[#stage]``) to live status.

    LOCAL refs resolve inside the owning project, honouring ``checkout_path``.
    EXTERNAL refs always resolve through mounts.json — a worktree of one repo
    has no counterpart checkout of another project, so the registered MAIN
    checkout is the only sensible target. A ref that does not resolve keeps
    ``found: False`` (the audit reports it; the reader decides severity).
    """
    parsed = parse_plan_ref(ref)
    if parsed is None:
        return {"ref": ref, "scope": "invalid", "found": False}
    external = parsed.is_external(owning_project)
    target_project = parsed.project if external else owning_project
    row: dict[str, Any] = {
        "ref": ref,
        "scope": "external" if external else "local",
        "project": target_project,
        "slug": parsed.slug,
        "found": False,
    }
    if parsed.stage:
        row["stage"] = parsed.stage
    try:
        data = _indexed_plan_state(
            target_project,
            parsed.slug,
            None if external else checkout_path,
            state_cache,
        )
    except Exception:  # noqa: BLE001 — resolution must degrade, not raise
        return row
    if not data:
        return row
    row["found"] = True
    row["status"] = dependency_row_state(data, parsed.stage)
    row["impl"] = data.get("impl", 0)
    row["title"] = data.get("title", "")
    if parsed.followup:
        # A ref that names one followup is answered by that followup, not by
        # the plan or section holding it, through the same derivation the
        # roadmap's section-edge rows take — status included, which is the
        # target plan's state even when the ref also names a section.
        row.update(
            followup_wait_state(data.get("followups") or [], parsed.followup, data)
        )
    return row


#: Compact dos/don'ts surfaced by read_plan(..., with_schema=True).
_DOS_DONTS = {
    "do": [
        "read_plan first for the current version; pass it as expected_version.",
        "use edit_plan with an ops list; one call carries several ops in order.",
        "give every followup one /reckon-build invocation line.",
        "slug='index' is a composed compatibility read; edit named resources with doc_type.",
        "use canonical types plan, research, or evidence; doc reads as research.",
        "use project:slug or project:slug#stage refs; bare same-project refs stay valid.",
        "depends_on/blocks share one plan-ref grammar; read_plan resolves them in deps.",
        "use depends_on only for executable prerequisites; research, evidence and specs use informs.",
        "landed/outcome records carry evidence_for naming the plans whose execution they record; informs is reserved for INPUTS.",
        "use roadmap for pending work, completion, ready/blocked sets, sprint order, critical paths, wiring findings.",
        "use edit_plan mode='text' for version-safe authored HTML replacements — one old_html/new_html pair or a replacements list applied in order; mode='state' for structured ops.",
    ],
    "dont": [
        "never set plan-version yourself — the server owns it.",
        "off-enum status/roi/effort/type or capability requirements are rejected at the write boundary.",
        "research/evidence cannot carry plan-only workflow or scheduling fields.",
        "distributed index writes are rejected with legacy_index_read_only guidance.",
        "create=True on an existing plan, or an edit on a missing plan, is rejected.",
        "never execute through an error-level roadmap wiring finding; repair and rescan.",
    ],
}

#: The edit_plan op vocabulary, inlined for the context injector.
_OP_VOCAB = {
    "set": "{op:'set', path:'<dotted>', value:<any>} — artifact scalars, decisions.<key>.<field>, followups.<id>.prompt, review scalars, the priority list, one top-level field on a sprint/milestone/blocker/project; impl clamps to 0..1, plan-only. A terminal 'status' is refused — use close.",
    "close": "{op:'close', status:'<terminal>', outcome, by[, superseded_by]} — closes a plan in one write: sets status and resolves every open followup with the outcome, naming every failing terminal guard together.",
    "append": "{op:'append', target:'<collection>', item:<obj|str>[, section][, key]} — plan followups/research/questions/comments/decisions; sprint items; timeline events; review findings. target 'sections' writes a section (item: id, title, body) or attaches a record to an existing <h2 id> (item: id, no body); effort_hours, capability and links are required on either shape.",
    "resolve": "{op:'resolve', target:'followups'|'questions'|'findings', id, by, outcome|resolution} — sets resolved_at/by and outcome/resolution; a finding's status derives from resolved_at.",
    "lock": "{op:'lock', key, choice, rationale, by} — merges the lock into decisions[key], keeping its authored title/context/choices.",
    "accept": "{op:'accept', key, by} — sets decisions[key].choice from its stored recommendation (recommended/recommended_by), recording when and by whom; refused with no recommendation.",
    "withdraw": "{op:'withdraw', key, reason, by} — withdraws an unlocked decision in one write, keeping its reason and date and taking it out of the roadmap's blockers; a locked or absent decision, or a withdrawal with no reason, is refused naming it.",
    "gate": "{op:'gate', id, section, gated_sections:[...], measure, required_evidence} — declares one open evidence gate.",
    "pass": "{op:'pass', id, evidence} — closes a declared gate as passed; evidence is required when gates.require_evidence is on.",
    "fail": "{op:'fail', id, evidence} — closes a declared gate as failed, preserving its negative evidence.",
    "retire_prose": "{op:'retire_prose', preimage:'<exact authored HTML>'} — removes one authored fragment outside every section[data-reckon], atomically with the batch's structured ops.",
    "insert_section": "{op:'insert_section', id, title, body, effort_hours, capability, links} — writes a new h2 with its typed section record; the same fields append requires on 'sections' are required.",
    "append_evidence": "{op:'append_evidence', plan, anchor, title, body} — appends one <section id=anchor> to that plan's landing record docs/evidence/archive/<plan>-landed.html, creating it when absent and refusing a repeated anchor.",
    "move": "{op:'move', target:'sprint_item', slug, to, to_version} — selects the source sprint; checks both versions, preserves item metadata.",
    "push": "{op:'push'} — marks the selected sprint active in one versioned write, leaving other sprints untouched.",
    "create": "edit_plan(..., expected_version=0, create=True) on a NEW slug → creates a plan or named project resource by doc_type. A plan at or beyond the project's pending-plan limit succeeds with a warning naming the limit, the pending count and the three pending plans nearest to closing.",
}


#: The view name that answers with the composed brief rather than a report.
BRIEF_VIEW = "brief"

#: Every view a single roadmap read composes: the terse views ``mcp_views``
#: serves plus the brief, which this module composes from the same report.
_RoadmapViewName = Literal["summary", "detail", "raw", "brief"]


def _roadmap_snapshot_target(
    project: str,
    checkout_path: str | None,
    sprint: str | None,
    max_paths: int,
    view: _RoadmapViewName | None,
    cursor: str | None,
    limit: int | None,
) -> tuple[dict[str, Path], dict[str, Any]] | None:
    """Return the trees and the request shape this call's answer belongs to.

    A snapshot is filed per project tree and per request shape, so a portfolio
    or graph target — or a read routed at an explicit checkout — has no single
    project to hold it and is answered as before. ``None`` means this call has
    no snapshot at all.
    """
    if (
        project in {"", "*"}
        or project.startswith("graph:")
        or checkout_path is not None
    ):
        return None
    from reckon import serve as serve_module

    try:
        mounts = dict(serve_module.mounts_for_snapshot())
    except OSError:
        return None
    return mounts, _roadmap_shape(sprint, max_paths, view, cursor, limit)


def _roadmap_shape(
    sprint: str | None,
    max_paths: int,
    view: _RoadmapViewName | None,
    cursor: str | None,
    limit: int | None,
) -> dict[str, Any]:
    """Return the request shape a composition answers, as the key carries it."""
    return {
        "sprint": sprint,
        "max_paths": max_paths,
        "view": view,
        "cursor": cursor,
        "limit": limit,
    }


def _roadmap_selected_view(
    project: str, view: _RoadmapViewName | None
) -> _RoadmapViewName | None:
    """Return the view this call composes, defaulted as the read defaults it.

    A single project's default is the brief: the composed lines a coordinator
    needs before choosing work, with the payload rows behind them. A portfolio
    or graph target has no single project to brief and keeps its own default,
    so a caller naming no view is sent to the brief only where the brief can
    answer.
    """
    if view is None and names_one_project(project):
        return BRIEF_VIEW
    return view


def _check_roadmap_view(view: str | None) -> None:
    """Refuse a view the roadmap read does not serve.

    The accepted set is the terse views' own validator plus the brief, which
    this module composes, so a name added to one is served by both without a
    second list to keep in step.
    """
    if (view or "").strip().lower() == BRIEF_VIEW:
        return
    normalize_roadmap_view(view)


def _brief_view(report: Mapping[str, Any]) -> dict[str, Any]:
    """Answer one project's read with the brief, text first and rows behind it.

    The summary's own fields ride along, composed by the function the
    ``summary`` view uses, so a reader of either gets one set of figures and
    the brief cannot drift from the report it was read from. ``project_brief``
    reads the report and adds no analysis of its own.
    """

    from reckon.project_brief import project_brief

    brief = project_brief(str(report.get("project") or ""), payload=report)
    composed = roadmap_view(report, view="summary", cursor=None, limit=None)
    return {
        "project": composed.get("project", ""),
        "view": BRIEF_VIEW,
        "text": brief.text,
        "lines": [
            {"key": line.key, "text": line.text, "values": dict(line.values)}
            for line in brief.lines
        ],
        **{
            key: value
            for key, value in composed.items()
            if key not in {"project", "view"}
        },
    }


def _roadmap_snapshot_scope(
    project: str,
    checkout_path: str | None,
    sprint: str | None,
    max_paths: int,
    view: _RoadmapViewName | None,
    cursor: str | None,
    limit: int | None,
) -> tuple[str, dict[str, Path], dict[str, Any]] | None:
    """Return the key this call's answer is valid under, or None when it has none.

    The key is what makes a hit safe: it carries the code stamp the process
    took once at startup, every mounted project's plan-write generation, and
    this project's live runs. The shape beside it names the request the answer
    was composed for, and it is what the snapshot is filed under.
    """
    target = _roadmap_snapshot_target(
        project, checkout_path, sprint, max_paths, view, cursor, limit
    )
    if target is None:
        return None
    mounts, shape = target
    from reckon import serve as serve_module

    key, _live_states = serve_module.roadmap_snapshot_key(
        project, mounts, _SERVER_CODE_STAMP, shape=shape
    )
    return key, mounts, shape


#: Why a read answered from a stored composition: the key it was made under
#: moved, and the recompute that would answer under the current one is running.
_ROADMAP_STALE_REASON = "the key moved and a recompute is in flight"


def _roadmap_stale_record(kwargs: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return the last composition this call's tree has for its shape, if any.

    This is the lookup both halves of the fallback share. It answers by tree and
    shape only, never by key: the key always moves on a busy fleet, and it is
    the recompute under the new key that has not arrived. A call with no stored
    record of its own shape, or one that composes from a tree which keeps no
    snapshot, gets ``None``.

    The checkout is resolved exactly as the read resolves it, because a
    snapshot belongs to the tree it was composed from: a call routed at an
    explicit checkout, or one whose process carries a run that redirects its
    own project into a worktree, composes from that tree and keeps no snapshot
    of it. Reaching past that to the mounted tree's record would answer a read
    of one tree with another tree's plan state.
    """
    project = str(kwargs.get("project") or "")
    try:
        selected_view = _roadmap_selected_view(project, kwargs.get("view"))
        _check_roadmap_view(selected_view)
    except ViewRequestError:
        # A view the read itself refuses has composed nothing, so it has no
        # stored answer to fall back to.
        return None
    max_paths = kwargs.get("max_paths")
    checkout_path = kwargs.get("checkout_path")
    if checkout_path is None:
        checkout_path = _run_scoped_read_root(project)
    target = _roadmap_snapshot_target(
        project,
        checkout_path,
        kwargs.get("sprint"),
        5 if max_paths is None else int(max_paths),
        selected_view,
        kwargs.get("cursor"),
        kwargs.get("limit"),
    )
    if target is None:
        return None
    mounts, shape = target
    from reckon import roadmap_snapshot as snapshot_module

    return snapshot_module.roadmap_snapshot_last(project, mounts.get(project), shape)


def _roadmap_has_stale_answer(kwargs: Mapping[str, Any]) -> bool:
    """Say whether this call has a stored answer, without building it.

    A roadmap read asks this before it waits, to decide whether to keep the
    reserve a stored answer needs. Building the answer to answer that question
    would carry a whole composition's payload through every read on the fleet
    only to discard it on all but the ones that time out.
    """
    return _roadmap_stale_record(kwargs) is not None


def _roadmap_stale_answer(kwargs: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return the last composition this call's tree has, marked stale.

    This is the fallback a roadmap read takes when its recompute has not
    finished with the reserve it keeps before its deadline; it is built at the
    moment the shortened wait expires, so the age it reports is the reader's
    own. A call with no stored record of its own shape gets ``None``, so it
    waits for its recompute and reports its deadline as it always did.
    """
    record = _roadmap_stale_record(kwargs)
    if record is None:
        return None
    from reckon import roadmap_snapshot as snapshot_module

    return snapshot_module.roadmap_stale_answer(record, _ROADMAP_STALE_REASON)


def _roadmap(
    project: str,
    checkout_path: str | None = None,
    sprint: str | None = None,
    max_paths: int = 5,
    view: _RoadmapViewName | None = None,
    cursor: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Answer from the project's snapshot when nothing it composes has moved.

    A warm read is composed of one project's plans and sprint state plus the
    mounted projects those plans name, and it re-establishes on every call
    that none of that moved by walking the covered tree. The key below answers
    that question without a walk, so a read that finds it unchanged returns
    the composition it made last time. A read that finds it changed recomposes
    through the existing path and stores what it composed, which is also what
    a cold process and a process whose stamp has moved past the snapshot do.
    """

    scoped = _roadmap_snapshot_scope(
        project, checkout_path, sprint, max_paths, view, cursor, limit
    )
    if scoped is not None:
        from reckon import serve as serve_module

        key, mounts, shape = scoped
        served = serve_module.roadmap_snapshot_load(
            project, mounts.get(project), key, shape=shape
        )
        if served is not None:
            return served
    result = _roadmap_scoped(
        project,
        checkout_path=checkout_path,
        sprint=sprint,
        max_paths=max_paths,
        view=view,
        cursor=cursor,
        limit=limit,
    )
    if scoped is not None:
        from reckon import serve as serve_module

        key, mounts, shape = scoped
        settled = _roadmap_snapshot_scope(
            project, checkout_path, sprint, max_paths, view, cursor, limit
        )
        # Every composition is stored as the tree's last answer for its shape,
        # whether or not the key held for the whole of it. On a busy fleet the
        # key moves during most compositions, so storing only the ones that
        # held leaves nothing for a read that cannot recompose in time to
        # answer from. A record whose key moved is marked not held, and that
        # mark is what keeps it from answering an exact-key read: a write that
        # landed while the read ran is newer than the composition, so the read
        # under the new key recomposes.
        held = settled is not None and settled[0] == key
        serve_module.roadmap_snapshot_store(
            project, mounts.get(project), key, result, shape=shape, held=held
        )
    return result


def _roadmap_scoped(
    project: str,
    checkout_path: str | None = None,
    sprint: str | None = None,
    max_paths: int = 5,
    view: _RoadmapViewName | None = None,
    cursor: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Scan plan dependencies and return executable work plus graph health.

    A single project's default answer, as the registered MCP wrapper resolves
    it, is ``view='brief'``: the composed lines that say what to do next, with
    the payload rows behind them. ``view='summary'`` gives the compact report
    of per-project completion, ready/blocked/deferred counts and finding
    totals; ``view='detail'`` adds a cursor-paginated findings page;
    ``view='raw'`` returns the lossless report. Portfolio scans keep
    ``view='summary'`` as their own default, because neither a portfolio nor a
    ``graph:<handle>`` target carries one project to brief: the graph target
    returns the derived cross-project dependency closure carried by its
    endpoint plan. Direct internal calls without ``view`` preserve the legacy
    raw response.
    ``checkout_path`` is accepted for a single project and follows the same
    worktree-routing contract as ``read_plan``.
    """

    if max_paths < 1 or max_paths > 50:
        return {
            "ok": False,
            "error": "invalid_max_paths",
            "detail": "max_paths must be between 1 and 50",
        }
    if (view or "").strip().lower() == BRIEF_VIEW and (
        project == "*" or project.startswith("graph:")
    ):
        return {
            "ok": False,
            "error": "invalid_view",
            "project": project,
            "detail": (
                "the brief answers one project's plans and runs; a portfolio or "
                "graph target carries no single project to brief, so name "
                "summary, detail or raw"
            ),
        }
    if project.startswith("graph:"):
        handle = project.removeprefix("graph:").strip()
        if checkout_path is not None:
            return {
                "ok": False,
                "error": "graph_checkout_path_unsupported",
                "handle": handle,
                "detail": "graph targets resolve across registered project mounts",
            }
        try:
            mounted: dict[str, dict[str, Any]] = {}
            for row in _list_projects().get("projects", []):
                if not isinstance(row, dict) or not row.get("name"):
                    continue
                mounted_project = str(row["name"])
                discovered = _discover_project(mounted_project)
                index_data, _version = read_plan(mounted_project, "index")
                project_rows = index_data.get("projects") or []
                manifest = (
                    project_rows[0]
                    if project_rows and isinstance(project_rows[0], dict)
                    else {}
                )
                inventory = [
                    _inventory_row(item) for item in discovered.get("inventory", [])
                ]
                followups_by_plan: dict[str, list[dict[str, Any]]] = {}
                for followup in list_followups_across(
                    mounted_project,
                    unresolved_only=False,
                ):
                    plan_slug = str(followup.get("plan_slug") or "")
                    if plan_slug:
                        followups_by_plan.setdefault(plan_slug, []).append(followup)
                for item in inventory:
                    if item.get("type", "plan") == "plan":
                        item["followups"] = followups_by_plan.get(
                            str(item.get("slug")), []
                        )
                mounted[mounted_project] = {
                    "inventory": inventory,
                    "sprints": list(discovered.get("sprints", [])),
                    "active_sprint_id": (
                        discovered.get("active_sprint_id")
                        or index_data.get("active_sprint_id")
                    ),
                    "project_manifest": manifest,
                    "docs_dir": _docs_dir_for_project(mounted_project),
                }
            return resolve_graph_target(handle, mounted)
        except GraphTargetError as exc:
            return {
                "ok": False,
                "error": "graph_target_unavailable",
                "handle": handle,
                "detail": str(exc),
            }
        except Exception as exc:  # noqa: BLE001 — MCP errors stay structured
            return {
                "ok": False,
                "error": "roadmap_error",
                "project": project,
                "detail": str(exc),
            }
    if project == "*":
        if checkout_path is not None:
            return {
                "ok": False,
                "error": "portfolio_checkout_path_unsupported",
                "detail": "select one project when using checkout_path",
            }
        listed = _list_projects()
        reports = []
        for item in listed.get("projects", []):
            if not isinstance(item, dict) or not item.get("name"):
                continue
            report = _roadmap(
                str(item["name"]),
                sprint=sprint,
                max_paths=max_paths,
                view="raw",
            )
            reports.append(report.get("data", report))
        valid = [report for report in reports if report.get("ok", True)]
        plan_count = sum(
            report.get("completion", {}).get("plans", 0) for report in valid
        )
        completed = sum(
            report.get("completion", {}).get("completed", 0) for report in valid
        )
        implementation_points = sum(
            report.get("completion", {}).get("implementation_pct", 0.0)
            * report.get("completion", {}).get("plans", 0)
            for report in valid
        )
        raw = {
            "project": "*",
            "portfolio": {
                "projects": len(valid),
                "plans": plan_count,
                "completed": completed,
                "lifecycle_completion_pct": round(100 * completed / plan_count, 1)
                if plan_count
                else 0.0,
                "implementation_pct": round(implementation_points / plan_count, 1)
                if plan_count
                else 0.0,
                "ready": sum(len(report.get("ready_now", [])) for report in valid),
                "blocked": sum(len(report.get("blocked", [])) for report in valid),
                "deferred": sum(len(report.get("deferred", [])) for report in valid),
                "wiring_findings": sum(
                    len(report.get("wiring_findings", [])) for report in valid
                ),
            },
            "projects": reports,
        }
        selected_view = view or "summary"
        try:
            return roadmap_view(
                raw,
                view=selected_view,
                cursor=cursor,
                limit=limit,
            )
        except ViewRequestError as exc:
            return error_response(exc.code, exc.message, hint=exc.hint)

    try:
        discovered = _discover_project(project, checkout_path)
        index_data, _version = read_plan(project, "index", checkout_path)
        project_rows = index_data.get("projects") or []
        project_manifest = (
            project_rows[0]
            if project_rows and isinstance(project_rows[0], dict)
            else {}
        )
        inventory = [_inventory_row(item) for item in discovered.get("inventory", [])]
        followups_by_plan: dict[str, list[dict[str, Any]]] = {}
        for followup in list_followups_across(
            project,
            unresolved_only=False,
            root=checkout_path,
        ):
            plan_slug = str(followup.get("plan_slug") or "")
            if plan_slug:
                followups_by_plan.setdefault(plan_slug, []).append(followup)
        for item in inventory:
            if item.get("type", "plan") == "plan":
                item["followups"] = followups_by_plan.get(str(item.get("slug")), [])
        raw = build_roadmap(
            project,
            inventory,
            list(discovered.get("sprints", [])),
            active_sprint_id=(
                discovered.get("active_sprint_id") or index_data.get("active_sprint_id")
            ),
            sprint_id=sprint,
            max_paths=max_paths,
            project_manifest=project_manifest,
            docs_dir=_docs_dir_for_project(project, checkout_path),
        )
        if view is None:
            return raw
        if str(view).strip().lower() == BRIEF_VIEW:
            return _brief_view(raw)
        try:
            return roadmap_view(raw, view=view, cursor=cursor, limit=limit)
        except ViewRequestError as exc:
            return error_response(exc.code, exc.message, hint=exc.hint)
    except Exception as exc:  # noqa: BLE001 — MCP errors stay structured
        return {
            "ok": False,
            "error": "roadmap_error",
            "project": project,
            "detail": str(exc),
        }


def _roadmap_deadline_tool() -> Callable[..., Any]:
    """The roadmap read as it is registered: under a deadline, with a fallback.

    The fallback is what makes a slow read answer instead of reporting the
    storage as slow: a call whose recompute outlives the reserve its deadline
    keeps is answered from the last composition its tree holds for its shape.
    """
    return _deadline_tool(
        _roadmap_tool,
        kind="read",
        response_budget=True,
        stale=_roadmap_stale_answer,
        stale_present=_roadmap_has_stale_answer,
        request_scope=True,
    )


def _roadmap_tool(
    project: str,
    checkout_path: str | None = None,
    sprint: str | None = None,
    max_paths: int = 5,
    view: _RoadmapViewName | None = None,
    cursor: str | None = None,
    limit: int | None = None,
    since: str | None = None,
) -> dict[str, Any]:
    """Return a transport-bounded roadmap by default for one project.

    Lossless single-project reports routinely exceed the MCP response ceiling,
    so clients request ``view='raw'`` explicitly. Portfolio and graph targets
    retain their existing defaults.

    ``since`` names an instant a previous read returned as its ``observed_at``,
    which is how a caller asks what moved in the meantime. A read that passes a
    ``since`` carries ``observed_at`` — the instant to pass back on the next read —
    and ``change_set``: the plan sections whose declaration moved, the sections
    their landing released, and the runs whose classification moved in the
    transition stream. A read that passes no ``since`` has asked no question
    about a window and is answered exactly as its view built it, carrying
    neither key, so ``view='raw'`` stays lossless.
    """

    # The roadmap read's own validator decides this, before the scan that builds
    # the report it would otherwise answer with.
    try:
        _check_roadmap_view(view)
    except ViewRequestError as error:
        return _view_refusal(error)
    selected_view = _roadmap_selected_view(project, view)
    if checkout_path is None:
        checkout_path = _run_scoped_read_root(project)
    answer = _roadmap(
        project,
        checkout_path=checkout_path,
        sprint=sprint,
        max_paths=max_paths,
        view=selected_view,
        cursor=cursor,
        limit=limit,
    )
    return with_change_set(answer, project, since, checkout_path)


def _crew(
    project: str | None = None,
    view: str = "summary",
    refresh: bool = False,
    checkout_path: str | None = None,
    plan: str | None = None,
    path: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    candidates: list[dict[str, Any]] | None = None,
    session: str | None = None,
    action: Literal[
        "resume",
        "session",
        "resume-ready",
        "sweep",
        "complete",
        "land",
        "dispose",
        "ack",
        "answer",
        "widen",
        "stop",
        "discard",
        "queue-edit",
        "queue-reprioritise",
        "queue-drop",
        "queue-hold",
        "queue-release",
    ]
    | None = None,
    run_id: str | None = None,
    notice_id: str | None = None,
    advice: str | None = None,
    dry_run: bool = False,
    node: str | None = None,
    section: str | None = None,
    member: str | None = None,
    classification: str | None = None,
    resumable: bool | None = None,
    newest_per_node: bool = False,
    source: str = "all",
    scope: str = "project",
    fields: list[str] | None = None,
    phase: str | None = None,
    mine: bool = False,
    gate: str | None = None,
    failure_classification: str | None = None,
    commits: list[str] | None = None,
    outcome: str | None = None,
    no_commit: str | None = None,
    tests_added: int | None = None,
    scope_changed: bool = False,
    completed_at: str | None = None,
    gate_command: str | None = None,
    gate_exit_status: int | None = None,
    gate_log_path: str | None = None,
    gate_log_digest: str | None = None,
    waive_suite_delta: str | None = None,
    waive_boundary_refusal: str | None = None,
    waive_resume_path: str | None = None,
    waive_unreviewed_promotion: str | None = None,
    waive_negative_control: str | None = None,
    accepted_paths: list[list[str]] | None = None,
    no_impl_change: str | None = None,
    waive_live_run: str | None = None,
    waive_domain_check: str | None = None,
    waive_unmerged_promotion: str | None = None,
    plan_link: str | None = None,
    unplanned_reason: str | None = None,
    dimension: str | None = None,
    finding_index: int | None = None,
    kind: str | None = None,
    reason: str | None = None,
    write_paths: list[str] | None = None,
    brief_path: str | None = None,
    done_when: str | None = None,
    time_budget: str | None = None,
    backend: str | None = None,
    model: str | None = None,
    priority: int | None = None,
    awaiting: str | None = None,
    decision: str | None = None,
    finding: str | None = None,
    acted: bool = False,
    note: str | None = None,
    declined: str | None = None,
    review_run: str | None = None,
) -> dict[str, Any]:
    """Read crew state or perform one recovery action through the crew surface.

    Deliberately one tool over read views and recovery actions
    rather than a tool per operation. Set ``action`` to ``resume``, ``session``
    or ``resume-ready`` to reach the same implementation as the corresponding
    crew CLI operation. Omit ``action`` for the read views below.

    Further actions carry the coordinator's write verbs, each calling the
    same function its CLI verb calls with the same arguments and returning the
    same JSON: ``complete`` (``run_id``, ``gate``, ``commits``, ``outcome``,
    ``failure_classification``, ``tests_added``, ``scope_changed``,
    ``completed_at``, ``checkout_path``, ``gate_command``, ``gate_exit_status``,
    ``gate_log_path``, ``gate_log_digest``, the ``waive_*`` reasons,
    ``accepted_paths``, ``no_impl_change``, ``plan_link``, ``unplanned_reason``,
    ``dry_run``), ``land`` (the same arguments, promoting then merging and
    pushing the reviewed head), ``dispose`` (``project``, ``run_id``,
    ``dimension``, ``finding_index``, ``kind``, ``node``, ``reason``), ``ack``
    (``run_id``, ``reason``, ``until``), ``answer`` (``project``, ``plan``,
    ``finding``, ``acted``, ``declined``, ``session``, ``review_run``), ``widen`` (``run_id``,
    ``write_paths``), ``stop`` (``run_id``) and ``discard`` (``run_id``). Three
    act on a request that has not launched: ``queue-edit`` (``run_id``,
    ``brief_path``, ``done_when``, ``write_paths``, ``time_budget``,
    ``backend``, ``model``), ``queue-reprioritise`` (``run_id``,
    ``priority``, ``reason``) and ``queue-drop`` (``run_id``, ``reason``),
    plus ``queue-hold`` and ``queue-release`` (one of ``run_id``, ``plan`` or
    ``session``, with optional ``reason``; a ``queue-hold`` whose ``awaiting``
    names the lead also carries ``decision``, the id of the recorded question
    that releases it, and is refused without one),
    each refusing a request that has left the waiting phases. A
    refused ``complete`` or ``land`` carries every failing guard in ``guards``.
    ``decisions`` reads all open questions waiting on the lead across mounted
    projects, ordered by the number of held requests and sections. Each row
    carries its question, context, options with the recommendation first,
    owning project/session/plan/section, recording time, and held request ids
    and section names. Unanswered plan decisions join the same read; missing
    historical ownership or recording time is null. Omit ``project`` or pass
    ``"*"`` for every mount, or name one to narrow the read.
    ``directory`` reads every live coordinator across the workstation, or one
    project's coordinators, and resolves a run or human node id to its owner.
    ``ledger``, ``records`` and ``summary`` read the project's committed runs —
    ``<repo>/docs/state/<project>/crew.json``, the durable half; ``scores``
    reads the per-dimension review scores those rows carry, filtered by
    ``plan``, ``node`` or ``run_id`` so a score is readable against the job that
    earned it, omitting a row with no stored review rather than reporting it as
    zeros and returning a stored review that never parsed with its status and
    no scores; ``live`` reads the never-committed pointers of runs still in
    flight, each carrying the
    classification :func:`reckon.crew.recovery.recover` would give it; ``drain`` derives
    the session-closure count, declared executable remainder, and recorded
    dispositions from those pointers;
    ``scopes`` reads live path claims and partitions the optional ordered
    ``candidates`` wave manifest into mutually independent serial lanes,
    reporting under ``candidate_wave`` whether such a wave was supplied — so
    an empty conflict list is not read as an evaluated wave with no conflicts
    when no wave was asked about — and marking each claim with the binding
    verdict the dispatch scope check itself would apply to that path;
    ``runs`` joins compact, filterable rows from live pointers and the ledger;
    its default project scope reads one repository, while workstation scope
    labels rows from every configured project with their owning repository;
    ``routing`` derives configuration cost and durability across every mounted
    ledger; ``fleet`` reads compact rows for every mounted project's cross-project rollup;
    ``flight`` reports the resolved routing config with the layer that supplied every value; and
    ``budget`` reports, per backend, whether a wave may open — read from what
    earlier runs recorded, so it spends nothing, and holding only where
    exhaustion was actually reported.
    The plan-review view needs project and plan, and returns the newest stored
    record, the unanswered finding ids of every stored review that still gates
    a section — each row naming its review — and delivered reports.
    ``lanes`` reports which configured endpoints will currently serve a dispatch
    and how much of each five-hour and weekly quota window remains. Consult it
    before choosing a lane; it reports availability only and never selects,
    ranks, or recommends one.
    Do not dispatch background work to an orchestrator lane: it runs the
    orchestrators; background work there costs orchestrator capacity, and
    saturating it stops every session rather than one node.

    ``obligations`` derives the duties one coordinator session still owes — each
    with its kind, run, age and next command — from the live pointers, the
    review store and the ledger, and needs ``session``.
    ``queue`` answers where the queue's work stands: every queued and
    awaiting-upstream request of ``project`` in the order admission launches by,
    each with its place, its session, plan section and lane, its priority, the
    wait it has served, the reason the admission ordering records for its place,
    and the hold that stops it where one does; then every pending review and
    every pending promotion, and each session's priority budget beside the
    points in use and the points free. Pass ``session`` to narrow it to one
    session's rows.
    ``velocity`` reports what the fleet delivered over the window ``since`` to
    ``until`` — promotions split implementation against review, landed lines in
    six classes, the seven-day deletion share, dispatch-to-completion and
    dispatch-to-promotion quantiles, attempts per landed node and the review
    share — by project, by lane, by day and in project-lane-day cells. It takes
    one ``project``, or ``"*"`` for every mounted checkout, and refuses by name
    when ``since`` is absent; ``until`` defaults to now. The answer is the
    per-project, per-lane and per-day tables plus the count of the
    project-lane-day cells. Every other block is served only when the caller
    names it in ``fields``, and the cells are paged by ``limit`` and ``cursor``
    like every other crew view's records; an unrecognised field is refused with
    the accepted set named.

    Pass ``session`` — the same id given to ``reckon crew dispatch`` — on
    ``live``: every run row gains ``mine``, and the watcher block reports
    ``session_attached`` plus the session-scoped ``attach_line``. Without it the
    answer is project-wide, which says a producer exists and says nothing about
    whether this session will hear its own runs finish. On ``drain``, it counts
    only that session toward closure and reports peer rows separately. On
    ``runs``, ``session`` filters the worker session identity carried by each
    compact row.

    Pass ``phase`` and ``mine`` on ``live`` to narrow it: ``phase`` keeps the
    live pointers in one phase, and ``mine`` keeps only the runs dispatched by
    the calling session, so it needs ``session`` and is refused without one.

    Pass ``fields`` to read only what you asked for: a ``live`` row is narrowed
    to the requested fields plus ``run_id``, and ``runs`` accepts the three
    fields a coordinator checks first — ``log_age_seconds``,
    ``commits_beyond_base`` and ``manifest_reported_status`` — drawn from the
    same classification ``live`` computes. An unknown field is refused with the
    accepted set named.

    ``checkout_path`` follows the same worktree-routing contract as
    ``read_plan``: with it, the ledger and the routing project layer resolve
    inside that checkout instead of the registered main one.
    """
    if action is None:
        refusal = _crew_argument_refusal(
            view,
            fields=fields,
            session=session,
            source=source,
            scope=scope,
        )
        if refusal is not None:
            return refusal
    if action in _WRITE_ACTIONS:
        return _crew_write_action(
            action,
            project=project,
            run_id=run_id,
            notice_id=notice_id,
            gate=gate,
            failure_classification=failure_classification,
            commits=commits,
            outcome=outcome,
            no_commit=no_commit,
            tests_added=tests_added,
            scope_changed=scope_changed,
            completed_at=completed_at,
            checkout_path=checkout_path,
            gate_command=gate_command,
            gate_exit_status=gate_exit_status,
            gate_log_path=gate_log_path,
            gate_log_digest=gate_log_digest,
            waive_suite_delta=waive_suite_delta,
            waive_boundary_refusal=waive_boundary_refusal,
            waive_resume_path=waive_resume_path,
            waive_unreviewed_promotion=waive_unreviewed_promotion,
            waive_negative_control=waive_negative_control,
            accepted_paths=accepted_paths,
            no_impl_change=no_impl_change,
            waive_live_run=waive_live_run,
            waive_domain_check=waive_domain_check,
            waive_unmerged_promotion=waive_unmerged_promotion,
            plan_link=plan_link,
            unplanned_reason=unplanned_reason,
            dry_run=dry_run,
            dimension=dimension,
            finding_index=finding_index,
            kind=kind,
            node=node,
            reason=reason,
            write_paths=write_paths,
            brief_path=brief_path,
            done_when=done_when,
            time_budget=time_budget,
            backend=backend,
            model=model,
            priority=priority,
            awaiting=awaiting,
            decision=decision,
            until=until,
            plan=plan,
            session=session,
            finding=finding,
            acted=acted,
            note=note,
            declined=declined,
            review_run=review_run,
        )
    if action is not None:
        return _crew_recover(
            action,
            project=project,
            run_id=run_id,
            advice=advice,
            dry_run=dry_run,
        )
    return serve_crew_view(
        view,
        refresh=refresh,
        project=project,
        checkout_path=checkout_path,
        plan=plan,
        path=path,
        since=since,
        until=until,
        limit=limit,
        cursor=cursor,
        candidates=candidates,
        session=session,
        run_id=run_id,
        node=node,
        section=section,
        member=member,
        classification=classification,
        resumable=resumable,
        newest_per_node=newest_per_node,
        source=source,
        scope=scope,
        fields=fields,
        phase=phase,
        mine=mine,
    )


# The action names are owned by the module that runs them, so the tool's own
# dispatch reads that one declaration rather than a second copy that a new
# action would have to be added to twice.
_WRITE_ACTIONS = frozenset(CREW_WRITE_ACTIONS)


def _crew_write_action(action: str, **kwargs: Any) -> dict[str, Any]:
    """Run one coordinator write action, carrying every failing guard on a refusal.

    The action runs through :mod:`reckon.mcp_crew_actions`, which calls the
    same implementation function the crew CLI verb calls, so the tool and the
    CLI answer one call identically. A promotion the tool refuses — ``complete``
    or ``land`` — is re-evaluated by the promotion's dry run, whose whole list
    of refusals rides the answer as ``guards``: a coordinator fixing a run by
    trial learns every way it falls short from one call rather than one refusal
    at a time.
    """
    from reckon.mcp_crew_actions import crew_action

    compact = {key: value for key, value in kwargs.items() if value is not None}
    answer = crew_action(action, **compact)
    if (
        action in ("complete", "land")
        and not answer.get("ok")
        and not compact.get("dry_run")
    ):
        guards = _promotion_guards(action, compact)
        if guards is not None:
            answer.setdefault("guards", guards["refusals"])
            answer.setdefault("invocation", guards.get("invocation") or "")
    return answer


def _promotion_guards(
    action: str, arguments: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The whole refusal list a refused promotion would raise, or ``None``.

    Read through the promotion module's own dry run, so the guards are the
    promotion's guards in its own order; the same evidence is what a passing
    promotion would have run against.
    """
    run_id = str(arguments.get("run_id") or "")
    if not run_id:
        return None
    from reckon.crew import promotion as promotion_module

    accepted = dict(arguments.get("accepted_paths") or ())
    try:
        return promotion_module.complete_dry_run(
            run_id,
            gate=str(arguments.get("gate") or ""),
            failure_classification=str(arguments.get("failure_classification") or ""),
            commits=tuple(arguments.get("commits") or ()),
            outcome=str(arguments.get("outcome") or ""),
            no_commit=str(arguments.get("no_commit") or ""),
            tests_added=arguments.get("tests_added"),
            scope_changed=bool(arguments.get("scope_changed")),
            completed_at=str(arguments.get("completed_at") or ""),
            root=arguments.get("checkout_path"),
            gate_check={
                "command": arguments.get("gate_command") or "",
                "exit_status": arguments.get("gate_exit_status"),
                "log_path": arguments.get("gate_log_path") or "",
                "log_digest": arguments.get("gate_log_digest") or "",
            },
            require_gate_check=True,
            suite_delta_waiver=str(arguments.get("waive_suite_delta") or ""),
            boundary_waiver=str(arguments.get("waive_boundary_refusal") or ""),
            resume_waiver=str(arguments.get("waive_resume_path") or ""),
            review_waiver=str(arguments.get("waive_unreviewed_promotion") or ""),
            negative_control_waiver=arguments.get("waive_negative_control") or "",
            accepted_paths=accepted,
            no_impl_change=str(arguments.get("no_impl_change") or ""),
            live_run_waiver=str(arguments.get("waive_live_run") or ""),
            domain_waiver=str(arguments.get("waive_domain_check") or ""),
            plan_link=str(arguments.get("plan_link") or ""),
            unplanned_reason=str(arguments.get("unplanned_reason") or ""),
        )
    except Exception:  # noqa: BLE001 - the guard read never masks the refusal
        return None


def _crew_recover(
    action: str,
    project: str | None = None,
    run_id: str | None = None,
    advice: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Recover a run a provider refusal stopped, through the CLI's own functions.

    Three actions, so a coordinator meeting a refusal never has to shell out:

    ``resume`` answers a stuck worker with ``advice`` in its own session,
    exactly as ``crew resume`` does — same :func:`resume_plan`, same spawn,
    same resumption record — and reports the session it reattached to plus the
    source that supplied it (pointer, stream, or the promoted ledger row). A
    run whose process is still alive is refused with the same message
    ``crew resume`` gives; resuming a live run is the error that needs a stop
    first.

    ``session`` answers the same question ``crew observe`` now answers for
    every run: the session id and its source, or — never a bare null — a
    stated absence naming every source that was consulted. It calls the same
    :func:`reckon.crew.resumption.resolve_session` the CLI calls, so the two
    surfaces cannot disagree about one run.

    ``resume-ready`` is the same action as ``crew resume --ready``: it resumes
    every run whose provider hold or declared external wait has ended, one
    resume per run, and ``dry_run`` reports what would be resumed without
    resuming anything.

    Every refusal here is a readable dict carrying its reason, never a raised
    exception — a coordinator reading a stack trace mid-outage is the state
    this surface exists to prevent.
    """
    if action not in ("resume", "session", "resume-ready", "sweep"):
        return {
            "ok": False,
            "error": "invalid_action",
            "detail": "action must be resume, session, or resume-ready",
        }
    if action in ("resume-ready", "sweep"):
        if not project:
            return {
                "ok": False,
                "error": "missing_project",
                "detail": "resume-ready needs project",
            }
        try:
            report = resumption_module.sweep(project, dry_run=dry_run)
        except crew_module.CrewError as exc:
            return {
                "ok": False,
                "error": "crew_error",
                "project": project,
                "detail": str(exc),
            }
        return {"ok": True, "action": "resume-ready", **report}

    if not run_id:
        return {
            "ok": False,
            "error": "missing_run_id",
            "detail": f"{action} needs run_id",
        }

    if action == "session":
        return {
            "ok": True,
            "action": action,
            **resumption_module.resolve_session(run_id),
        }

    # action == "resume"
    if not advice:
        return {
            "ok": False,
            "error": "missing_advice",
            "detail": "resume needs advice",
        }
    try:
        record = crew_module.read_pointer(run_id)
    except crew_module.CrewError as exc:
        return {
            "ok": False,
            "error": "crew_error",
            "run_id": run_id,
            "detail": str(exc),
        }
    resolved = resumption_module.resolve_session(run_id, record=record)
    project_name = str(record.get("project") or "")
    config = None
    if project_name:
        try:
            config = flight_module.resolve(
                project_name, checkout_path=record.get("repo")
            ).config
        except flight_module.FlightConfigError as exc:
            return {
                "ok": False,
                "error": "flight_error",
                "run_id": run_id,
                "detail": str(exc),
            }
    from reckon.crew.dispatch import LanePaused

    try:
        # The MCP door reaches the same launch the sweep and the command line
        # do, so the done-status reset, the in-flight marker and the attempt
        # record are not re-composed here where they could drift from the
        # launcher that writes the attempt. The spawn is the package attribute
        # this door has always launched through, handed in so an override
        # installed on it still reaches the launch.
        result = resumption_module._resume(
            run_id,
            record,
            config=config,
            advice=advice,
            launcher=crew_module._spawn,
        )
    except LanePaused as exc:
        return {
            "ok": False,
            "error": "lane-paused",
            "run_id": run_id,
            "detail": str(exc),
            "reason": exc.gate.get("reason"),
            "lane_gate": exc.gate,
        }
    except crew_module.BudgetHold as exc:
        return {
            "ok": False,
            "error": "budget-hold",
            "run_id": run_id,
            "detail": str(exc),
            "hold": exc.verdict,
        }
    except crew_module.CrewError as exc:
        return {
            "ok": False,
            "error": "crew_error",
            "run_id": run_id,
            "detail": str(exc),
        }
    plan = result["plan"]
    return {
        "ok": True,
        "action": action,
        "run_id": run_id,
        "pid": result["pid"],
        "log_path": result["log_path"],
        "resumed_turn": result["turn"],
        "session_id": resolved["session_id"],
        "session_source": resolved["source"],
        **plan.as_dict(),
    }


# ── audit — plan-schema conformance audit (warn half; never mutates) ────────


def _audit_document(
    path: str,
    *,
    project: str | None,
    checkout_path: str | None,
    check_links: bool,
) -> dict[str, Any]:
    """Return the CLI document audit findings without printing or mutating."""

    document = Path(path).expanduser()
    if not document.is_absolute():
        base = (
            Path(checkout_path).expanduser().resolve()
            if checkout_path is not None
            else Path.cwd()
        )
        document = base / document
    document = document.resolve()
    findings = audit_file(document, project=project)
    if check_links:
        findings += audit_links([document], document.parent, project=project).get(
            document, []
        )
        findings.sort(key=lambda item: SEVERITIES.index(item.severity))
    rows = [
        {"severity": item.severity, "code": item.code, "message": item.message}
        for item in findings
    ]
    counts = {
        "total": len(rows),
        "by_severity": _rollup_counts([item["severity"] for item in rows]),
        "by_category": {},
        "by_code": _rollup_counts([item["code"] for item in rows]),
    }
    errors = [item for item in rows if item["severity"] == "error"]
    return {
        "ok": not errors,
        "project": project or "",
        "path": str(document),
        "checked": 1,
        "conformant": 0 if errors else 1,
        "violations": (
            [{"slug": document.stem, "errors": [item["message"] for item in errors]}]
            if errors
            else []
        ),
        "findings": rows,
        "finding_counts": counts,
        "rollups_recomputed": False,
        "reindexed": False,
    }


def _audit_plan_state(path: Path) -> PlanState:
    """Return the lenient :class:`PlanState` for one authored document.

    Derived from the shared ``read_state_file`` parse, so a plan file's soup is
    built once per read however many readers ask for it: routing this through
    ``_plan_html.from_html`` built a soup of its own beside the parse the rest
    of the audit already reaches. Keying the validation on the file's stat
    identity through :func:`reckon.file_memo.memoized` reuses it while the bytes
    are unchanged — moving size, mtime or inode re-parses — and the memo hands
    back a deep copy, so a caller that mutates the state cannot poison the next
    reader.
    """
    from reckon.file_memo import memoized

    return memoized(
        "audit_plan_state",
        path,
        lambda: PlanState.model_validate(_plan_html.read_state_file(path)),
    )


def _audit(
    project: str | None = None,
    checkout_path: str | None = None,
    view: str | None = None,
    cursor: str | None = None,
    limit: int | None = None,
    path: str | None = None,
    check_links: bool = False,
) -> dict[str, Any]:
    """Audit a project, or one authored document, through one shared scan.

    The audit's own resource walk, discovery, index read and lifecycle pass all
    reach :func:`iter_resources`, so the whole read runs inside one
    :func:`resource_scan_scope`: the tree is walked once and its identification
    memo is reused, instead of the audit walking the tree beside the scan.
    """

    with resource_scan_scope() as dropped:
        return _audit_read(
            project,
            checkout_path,
            view=view,
            cursor=cursor,
            limit=limit,
            path=path,
            check_links=check_links,
            dropped=dropped,
        )


def _audit_read(
    project: str | None = None,
    checkout_path: str | None = None,
    view: str | None = None,
    cursor: str | None = None,
    limit: int | None = None,
    path: str | None = None,
    check_links: bool = False,
    dropped: dict[tuple[str, str], list[tuple[Path, str]]] | None = None,
) -> dict[str, Any]:
    """Audit every plan in a project against the PlanState schema (the WARN half
    of reject-write-warn-doctor) and recompute the index rollups.

    For each plan HTML, parse it leniently then run validate_for_write semantics
    NON-RAISINGLY, collecting any messages. Recomputes sprint/milestone/projects
    rollups in the response (inventory[] stays synthesised live — not persisted).
    Returns { project, checked, conformant, violations:[{slug, errors}],
    rollups_recomputed: True, reindexed: False }.

    Pass ``path`` to validate one authored HTML document with the same checks as
    ``reckon audit-doc``; ``check_links`` adds its corpus-aware link checks.

    WARN/report ONLY — this NEVER mutates a plan or writes index.json. (Distinct
    from the CLI `reckon doctor`, which checks infra/skills/mounts, not schema.)
    With ``checkout_path``, the audit runs against that checkout's docs/state
    instead of the mounts-registered main checkout. Pass ``view="summary"`` for
    compact counts, ``view="detail"`` for paginated findings, or ``view="raw"``
    for the exact legacy audit payload. Omitting ``view`` preserves the legacy
    response unchanged.
    """
    if path is not None:
        raw = _audit_document(
            path,
            project=project,
            checkout_path=checkout_path,
            check_links=check_links,
        )
        if view is None:
            return raw
        try:
            return audit_view(
                project or "document",
                raw,
                view=view,
                cursor=cursor,
                limit=limit,
            )
        except ViewRequestError as exc:
            return error_response(exc.code, exc.message, hint=exc.hint)
    if not project:
        return {
            "ok": False,
            "error": "missing_project_or_path",
            "detail": "audit needs project or path",
        }
    if view is not None:
        raw = _audit_read(project, checkout_path, dropped=dropped)
        try:
            return audit_view(
                project,
                raw,
                view=view,
                cursor=cursor,
                limit=limit,
            )
        except ViewRequestError as exc:
            return error_response(exc.code, exc.message, hint=exc.hint)

    docs_dir = _docs_dir_for_project(project, checkout_path)
    if docs_dir is None:
        hint = (
            f"check checkout_path {checkout_path!r} contains a docs/ dir"
            if checkout_path is not None
            else "check mounts.json"
        )
        return {
            "ok": False,
            "error": f"no docs dir for project {project!r} — {hint}",
        }

    checked = 0
    violations: list[dict[str, Any]] = []
    compatibility_records: list[tuple[str, str, str]] = []
    resource_collisions: list[tuple[str, str, str]] = []
    html_files: list[Path] = []
    seen_resources: dict[tuple[str, str], Path] = {}
    # Resources come from the read's one shared scan; the audit keeps no walk
    # of its own. The scan drops a file whose location conflicts with its
    # declared type, recording it, and the invalid-resource-path findings are
    # reported from that record below.
    for resource in iter_resources(
        docs_dir, project, include_archived=False, ignore_invalid=True
    ):
        if resource.type not in {"plan", "research", "evidence"}:
            continue
        html_file = resource.path
        resource_key = (resource.type, resource.slug)
        existing_path = seen_resources.get(resource_key)
        if existing_path is not None:
            resource_collisions.append(
                (
                    resource.identity.key,
                    str(existing_path.relative_to(docs_dir)),
                    str(html_file.relative_to(docs_dir)),
                )
            )
        else:
            seen_resources[resource_key] = html_file
        html_files.append(html_file)
        try:
            state = _audit_plan_state(html_file)
        except Exception as e:  # noqa: BLE001 — audit must not crash on one bad file
            violations.append({"slug": html_file.stem, "errors": [f"parse error: {e}"]})
            checked += 1
            continue
        slug = state.slug or html_file.stem
        compatibility_records.extend(
            (slug, str(html_file.relative_to(docs_dir)), warning)
            for warning in state.compatibility_warnings
        )
        checked += 1
        try:
            state.validate_for_write()
        except ValueError as e:
            lines = [ln.strip(" -") for ln in str(e).splitlines() if ln.strip()]
            # Drop the leading "PlanState.validate_for_write failed:" header line.
            lines = [ln for ln in lines if not ln.endswith("failed:")]
            violations.append({"slug": slug, "errors": lines})

    invalid_resources = [
        (str(invalid_path.relative_to(docs_dir)), message)
        for invalid_path, message in (dropped or {}).get((str(docs_dir), project), [])
    ]

    findings: list[dict[str, Any]] = []
    project_state_findings = audit_project_state(docs_dir, project)
    if project_state_findings:
        findings.extend(
            [
                _finding(
                    "project-state",
                    item["code"],
                    item["severity"],
                    item["message"],
                )
                for item in project_state_findings
            ]
        )
        return {
            "project": project,
            "checked": checked,
            "conformant": max(0, checked - len(violations)),
            "violations": violations,
            "findings": findings,
            "summary": {
                "errors": sum(
                    1 for item in findings if item.get("severity") == "error"
                ),
                "warnings": 0,
            },
            "ok": False,
        }

    plans = _filter_inventory(
        [
            _inventory_row(item)
            for item in _discover_project(project, checkout_path).get("inventory", [])
        ]
    )
    findings.extend(_tag_audit_findings(project, _tag_inventory(plans)))
    plan_lookup = {plan["slug"]: plan for plan in plans if plan.get("slug")}
    followups = list_followups_across(project, unresolved_only=True, root=checkout_path)
    questions = list_questions_across(project, unresolved_only=True, root=checkout_path)
    index_data, _ = read_plan(project, "index", checkout_path)

    for resource_id, first_path, second_path in resource_collisions:
        findings.append(
            _finding(
                "resources",
                "duplicate-resource-identity",
                "error",
                f"{resource_id} resolves to both {first_path} and {second_path}",
                path=second_path,
            )
        )
    for invalid_path, message in invalid_resources:
        findings.append(
            _finding(
                "resources",
                "invalid-resource-path",
                "error",
                message,
                path=invalid_path,
            )
        )
    for slug, compatibility_path, warning in compatibility_records:
        findings.append(
            _finding(
                "compatibility",
                "legacy-capability-tier",
                "warn",
                warning,
                slug=slug,
                path=compatibility_path,
            )
        )
    for sprint_record in index_data.get("sprints", []):
        if not isinstance(sprint_record, dict):
            continue
        for item in sprint_record.get("items", []):
            if (
                not isinstance(item, dict)
                or not item.get("tier")
                or item.get("capability")
            ):
                continue
            findings.append(
                _finding(
                    "compatibility",
                    "legacy-capability-tier",
                    "warn",
                    (
                        f"sprint {sprint_record.get('id') or '<no-id>'} item "
                        f"{item.get('slug') or '<no-slug>'}: legacy tier maps "
                        "on read; persist capability explicitly to migrate"
                    ),
                    slug=item.get("slug"),
                    path="state/index.json",
                )
            )
    for artifact in plans:
        artifact_type = artifact.get("type", "plan")
        if artifact_type == "research" and not artifact.get("informs"):
            findings.append(
                _finding(
                    "provenance",
                    "unlinked-research",
                    "warn",
                    f"{artifact['slug']}: research does not declare informs",
                    slug=artifact.get("slug"),
                    path=(f"{artifact['href']}.html" if artifact.get("href") else None),
                )
            )
        if artifact_type == "evidence" and not (
            artifact.get("evidence_for") or artifact.get("verifies")
        ):
            findings.append(
                _finding(
                    "provenance",
                    "unlinked-evidence",
                    "warn",
                    f"{artifact['slug']}: evidence does not declare evidence_for or verifies",
                    slug=artifact.get("slug"),
                    path=(f"{artifact['href']}.html" if artifact.get("href") else None),
                )
            )
    try:
        for item in audit_lifecycle(project=project, docs_dir=docs_dir):
            # A row's own severity is authoritative; the flag-derived value is
            # the fallback for a row that authors none. MISSING_IMPL is that
            # row — doccheck leaves its severity at the dataclass default — so
            # its flag-derived error stands. Every other row carries a severity
            # the flag cannot recover (a shipped plan still listed by an open
            # sprint is info, not warn).
            severity = (
                "error"
                if item.flag == "MISSING_IMPL"
                else getattr(item, "severity", None) or "warn"
            )
            findings.append(
                _finding(
                    "lifecycle",
                    item.flag,
                    severity,
                    f"{item.slug}: {item.flag} (age={item.age_days}d, impl={item.impl}, last={item.last_modified})",
                    slug=item.slug,
                    path=(
                        f"{plan_lookup[item.slug]['href']}.html"
                        if item.slug in plan_lookup
                        and plan_lookup[item.slug].get("href")
                        else None
                    ),
                    extra={
                        "age_days": item.age_days,
                        "impl": item.impl,
                        "last_modified": item.last_modified,
                    },
                )
            )
    except Exception as exc:  # noqa: BLE001 — audit should degrade, not fail
        _LOGGER.warning("plan hygiene audit unavailable: %s", exc)
    try:
        link_findings = audit_links(html_files, docs_dir, project=project)
        for linked_path, path_findings in link_findings.items():
            rel = str(linked_path.relative_to(docs_dir))
            slug = linked_path.stem
            findings.extend(
                [
                    _finding(
                        "references",
                        item.code,
                        item.severity,
                        item.message,
                        slug=slug,
                        path=rel,
                    )
                    for item in path_findings
                ]
            )
    except Exception as exc:  # noqa: BLE001 — audit should degrade, not fail
        _LOGGER.warning("link audit unavailable: %s", exc)
    # External (cross-project) refs: doccheck's per-file pass is corpus-local
    # by design, so qualified refs are resolved here, where mounts are known.
    ref_state_cache: dict[Any, dict[str, dict[str, Any]]] = {}
    for artifact in plans:
        for field in ("depends_on", "blocks"):
            for ref in artifact.get(field) or []:
                parsed = parse_plan_ref(ref)
                if parsed is None or not parsed.is_external(project):
                    continue
                resolved = _resolve_plan_ref(ref, project, None, ref_state_cache)
                if resolved.get("found"):
                    continue
                mounted = _docs_dir_for_project(parsed.project) is not None
                findings.append(
                    _finding(
                        "references",
                        "dangling-external-ref"
                        if mounted
                        else "unmounted-external-project",
                        "warn",
                        (
                            f"{artifact['slug']}: {field} external ref {ref!r} "
                            + (
                                "does not resolve in its mounted project"
                                if mounted
                                else "names a project absent from mounts.json"
                            )
                        ),
                        slug=artifact.get("slug"),
                    )
                )
    findings.extend(_audit_sprint_findings(index_data, plans))
    discovered = _discover_project(project, checkout_path)
    project_rows = index_data.get("projects") or []
    roadmap = build_roadmap(
        project,
        plans,
        list(discovered.get("sprints", [])),
        active_sprint_id=(
            discovered.get("active_sprint_id") or index_data.get("active_sprint_id")
        ),
        project_manifest=(
            project_rows[0]
            if project_rows and isinstance(project_rows[0], dict)
            else {}
        ),
        docs_dir=docs_dir,
    )
    existing_findings = {
        (item.get("code"), item.get("slug"), item.get("message")) for item in findings
    }
    findings.extend(
        item
        for item in roadmap["wiring_findings"]
        if (item.get("code"), item.get("slug"), item.get("message"))
        not in existing_findings
    )

    rollups = {
        "sprints": discovered.get("sprints", []),
        "milestones": discovered.get("milestones", []),
        "plans": sum(1 for item in plans if item.get("type", "plan") == "plan"),
        "artifacts": len(plans),
        "summary": _discovery_summary(
            project,
            plans,
            followups,
            questions,
            sprints=list(discovered.get("sprints") or []),
            all_plans=plan_lookup,
            docs_dir=docs_dir,
        ),
    }
    finding_counts = {
        "total": len(findings),
        "by_severity": _rollup_counts([finding["severity"] for finding in findings]),
        "by_category": _rollup_counts([finding["category"] for finding in findings]),
        "by_code": _rollup_counts([finding["code"] for finding in findings]),
    }

    return {
        "project": project,
        "checked": checked,
        "conformant": checked - len(violations),
        "violations": violations,
        "findings": findings,
        "finding_counts": finding_counts,
        "rollups": rollups,
        "rollups_recomputed": True,
        "reindexed": False,
    }


def _audit_tool(
    project: str | None = None,
    checkout_path: str | None = None,
    view: str | None = None,
    cursor: str | None = None,
    limit: int | None = None,
    path: str | None = None,
    check_links: bool = False,
) -> dict[str, Any]:
    """Return a compact project audit by default and preserve document reads.

    Project audits default to ``summary`` because their lossless finding lists
    routinely exceed the MCP transport. Request ``view='raw'`` explicitly for
    those lists. A path without a view still returns that document's own exact
    findings, matching the command-line document audit.
    """

    selected_view = view
    if view is None and path is None and project is not None:
        selected_view = "summary"
    if checkout_path is None:
        checkout_path = _run_scoped_read_root(project)
    return _audit(
        project=project,
        checkout_path=checkout_path,
        view=selected_view,
        cursor=cursor,
        limit=limit,
        path=path,
        check_links=check_links,
    )


def _field_declares_list(annotation: Any) -> bool:
    """Return whether a pydantic field annotation declared the value as a list.

    Unwraps ``Annotated`` and the ``X | None`` optional form so a nullable
    list field — the shape every list argument on this surface uses — is
    still recognised.
    """

    while True:
        origin = get_origin(annotation)
        if origin is Annotated:
            annotation = get_args(annotation)[0]
            continue
        if origin in (Union, UnionType):
            members = [a for a in get_args(annotation) if a is not type(None)]
            if len(members) == 1:
                annotation = members[0]
                continue
            return False
        return origin is list


def _reject_unknown_tool_arguments(tool_name: str) -> None:
    """Make one FastMCP entry refuse misspelled parameters before dispatch.

    The strict wrapper also accepts, for every argument the model declares as
    a list, a JSON text that parses to a list: a client may serialise a list
    argument into a string, and the parsed list validates identically to one
    delivered as a list. Only a list argument is treated this way — a text
    argument whose content happens to parse as JSON is passed through
    untouched, text that does not parse is left for normal field validation,
    and unknown parameter names are still rejected.
    """

    from pydantic import ConfigDict, model_validator

    tool = next(
        item for item in mcp._tool_manager.list_tools() if item.name == tool_name
    )
    argument_model = tool.fn_metadata.arg_model
    accepted = tuple(argument_model.model_fields)
    accepted_text = ", ".join(accepted)
    list_arguments = frozenset(
        name
        for name, field in argument_model.model_fields.items()
        if _field_declares_list(field.annotation)
    )

    class StrictArguments(argument_model):
        model_config = ConfigDict(
            **dict(argument_model.model_config),
            extra="forbid",
        )

        @model_validator(mode="before")
        @classmethod
        def reject_unknown(cls, value: Any) -> Any:
            if not isinstance(value, dict):
                return value
            unknown = sorted(set(value) - set(accepted))
            if unknown:
                names = ", ".join(unknown)
                raise ValueError(
                    f"Unknown parameters: {names}. "
                    f"Accepted parameters: {accepted_text}."
                )
            decoded = None
            for argument in list_arguments:
                candidate = value.get(argument)
                if not isinstance(candidate, str):
                    continue
                try:
                    parsed = json.loads(candidate)
                except json.JSONDecodeError:
                    continue
                if not isinstance(parsed, list):
                    continue
                if decoded is None:
                    decoded = dict(value)
                decoded[argument] = parsed
            return decoded if decoded is not None else value

    tool.fn_metadata.arg_model = StrictArguments
    tool.parameters = StrictArguments.model_json_schema(by_alias=True)
    _REGISTERED_TOOL_PARAMS[tool_name] = accepted
    _REGISTERED_TOOL_REQUIRED[tool_name] = tuple(
        name
        for name, field in argument_model.model_fields.items()
        if field.is_required()
    )


# ── Register tools with SDK ────────────────────────────────────────────────
#
# Agent-facing MCP surface = read_plan + edit_plan + roadmap + audit + crew.
# The granular _funcs below remain for tests/internal use but are
# intentionally NOT registered (collapsed per the schema-and-tooling plan);
# full removal is a later cleanup. read_plan folds the 5 legacy reads
# (list_plans/list_projects/list_sprints/list_followups/list_questions) via
# its discovery + with_schema modes; edit_plan folds the granular mutators via
# its set/append/resolve/lock/move + create ops; crew reads run state over
# several views plus the resume, session and resume-ready recovery actions, so a
# coordinator can answer a provider refusal without shelling out to the CLI.

if mcp is not None:
    read_plan_tool = mcp.tool(name="read_plan")(
        _refuse_when_stale(
            _deadline_tool(
                _read_plan_tool,
                kind="read",
                path_hint=_plan_path_hint,
                response_budget=True,
                request_scope=True,
            ),
            name="read_plan",
        )
    )
    edit_plan_tool = mcp.tool(name="edit_plan")(
        _refuse_when_stale(
            _deadline_tool(_edit_plan_tool, kind="write", path_hint=_plan_path_hint),
            name="edit_plan",
        )
    )
    roadmap_tool = mcp.tool(name="roadmap")(
        _refuse_when_stale(_roadmap_deadline_tool(), name="roadmap")
    )
    audit_tool = mcp.tool(name="audit")(
        _refuse_when_stale(
            _deadline_tool(
                _audit_tool,
                kind="read",
                path_hint=_document_path_hint,
                response_budget=True,
                request_scope=True,
            ),
            name="audit",
        )
    )
    crew_tool = mcp.tool(name="crew")(
        _refuse_when_stale(
            _deadline_tool(
                _crew,
                kind=_crew_call_kind,
                response_budget=True,
                request_scope=True,
            ),
            name="crew",
        )
    )
    for tool_name in ("read_plan", "edit_plan", "roadmap", "audit", "crew"):
        _reject_unknown_tool_arguments(tool_name)


# ── Entrypoint ────────────────────────────────────────────────────────────


def main(
    transport: str | None = None,
    host: str | None = None,
    port: int | None = None,
    name: str | None = None,
) -> None:
    """Run the server on stdio, or as this node's one shared network server.

    The network form is what lets ten workers on a node share one server
    instead of starting ten. It runs through :mod:`reckon.mcp_shared`, which
    holds this node's single-instance lock: a second invocation on the same
    node finds the first server serving and returns rather than binding a
    second endpoint. The stdio form stays the default, so an operator-declared
    per-worker server is unchanged.
    """
    if not _HAS_MCP or mcp is None:
        msg = (
            "mcp package not found. Install with:\n"
            "  uv pip install mcp\n"
            "or via the project:\n"
            "  uv pip install -e ~/Code/reckon\n"
        )
        raise SystemExit(msg)
    from reckon import mcp_shared

    transport = transport or os.environ.get(mcp_shared.TRANSPORT_ENV) or "stdio"
    if transport == "stdio":
        mcp.run(transport="stdio")
        return
    if transport != "streamable-http":
        raise SystemExit(f"unknown MCP transport: {transport}")
    host = host or os.environ.get(mcp_shared.HOST_ENV) or mcp_shared.DEFAULT_HOST
    port = port if port is not None else int(os.environ.get(mcp_shared.PORT_ENV) or 0)
    name = name or os.environ.get(mcp_shared.NAME_ENV) or mcp_shared.DEFAULT_NAME

    def run_shared(bound_host: str, bound_port: str | int) -> None:
        # One process serves every client, and an HTTP request carries no
        # session state the tools depend on, so no per-client session is kept
        # resident and the footprint does not grow with the worker count.
        mcp.settings.host = bound_host
        mcp.settings.port = int(bound_port)
        mcp.settings.stateless_http = True
        mcp.run(transport="streamable-http")

    record = mcp_shared.serve(name, run_shared, host=host, port=port)
    if record.pid != os.getpid():
        # Another process already serves this node; leave it serving.
        logging.getLogger(__name__).info(
            "shared MCP server %r already serving at %s", name, record.url
        )


if __name__ == "__main__":
    main()
