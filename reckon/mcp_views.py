"""Progressive, human-readable response views for Reckon's MCP tools."""

from __future__ import annotations

import base64
import copy
import json
import re
import sqlite3
import subprocess
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup, Tag

from reckon import _backends, ledger
from reckon import budget as budget_module
from reckon._plan_html import (
    RECKON_ATTRIBUTE,
    authored_section_headings,
    machinery_kind,
    section_prose,
    section_record_id,
)
from reckon._timestamps import parse_utc
from reckon.crew import lane_document as lane_document_module
from reckon.crew import rollout as rollout_module
from reckon.crew import staleness as staleness_module
from reckon.crew.runs import (
    _repository_relative_scope,
    _scopes_overlap,
    accepts_keyword,
)
from reckon.doccheck import lifecycle_staleness, modified_age_days
from reckon.evidence import EXECUTABLE_SECTION_ROLES
from reckon.lifecycle import (
    TERMINAL_STATUSES,
    effective_status,
    is_section_scoped,
    unresolved_dependencies,
)
from reckon.live_run_classification import (
    BLOCKED_RUN_CLASSIFICATION,
    run_classification,
    run_classification_record,
)
from reckon.live_run_classification import (
    recorded_live_run_classifications as _recorded_live_run_classifications,
)
from reckon.project_state import _natural_identifier_key

VIEW_NAMES = frozenset(
    {"summary", "detail", "history", "version", "raw", "schema", "section", "why"}
)
#: The view names a typed resource function composes. ``why`` is served only by
#: ``read_plan``, which routes it to ``reckon.why_view`` before any typed view is
#: asked, and no typed function builds that shape — so accepting the name in
#: them would answer it with whatever shape the function fell through to. They
#: refuse it by normalising against this set, which is one rule rather than a
#: refusal written into each caller.
TYPED_VIEW_NAMES = VIEW_NAMES - {"why"}
#: Summary input key carrying a plan's assembled blocker state. The reading
#: surface that owns a plan's holds fills it with ``roadmap.plan_blocker_state``'s
#: answer; a summary that finds no such answer — a direct ``resource_view``
#: call, or a plan outside the inventory — falls back to its own assembly.
BLOCKER_STATE_KEY = "blocker_state"
#: The response shapes a roadmap read serves. Declared here, beside the read
#: that serves them, so a caller judging the argument before the scan reads the
#: same set the read enforces rather than a copy of it.
ROADMAP_VIEW_NAMES = ("summary", "detail", "raw")
RESOURCE_TYPES = frozenset(
    {
        "plan",
        "research",
        "evidence",
        "sprint",
        "milestone",
        "blocker",
        "timeline",
        "project",
        "review",
        "audit",
    }
)
DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100
RESPONSE_SCHEMA_VERSION = 2
MAX_SELECTOR_LENGTH = 128
MAX_CURSOR_LENGTH = 256
MAX_ERROR_TEXT_LENGTH = 512
MAX_ERROR_COLLECTION_ITEMS = 25
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# Quota readings are whole percentages, so a 94% threshold leaves six
# distinguishable percentage points before exhaustion rather than treating
# quantisation noise as a dispatchable margin.
AT_RISK_USED_PERCENT = 94
# Forty-seven minutes is less than one sixth of the shortest reported
# 300-minute window; older evidence cannot support a claim about serving now.
QUOTA_READING_STALE_AFTER = timedelta(minutes=47)

AMPLE_SERVING_STATE = "will_serve"
AT_RISK_SERVING_STATE = "at_risk"
STALE_SERVING_STATE = "stale"
EXHAUSTED_SERVING_STATE = "exhausted"
UNMEASURED = "unmeasured"
BORROWED = "borrowed"

_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: dict[tuple[int, str], tuple[object, datetime, dict[str, Any]]] = {}
_ATTEMPT_CACHE_LOCK = threading.RLock()
_ATTEMPT_CACHE: dict[tuple[Any, ...], tuple[object, Any]] = {}
_ATTEMPT_CACHE_LIMIT = 64


def _unmeasured_reason(value: object) -> str | None:
    """Return an explicit receipt gap reason, or ``None`` for a measurement."""

    if isinstance(value, rollout_module.Unmeasured):
        return str(value.value)
    return None


def _receipt_observed_at(run: Mapping[str, Any]) -> str | None:
    """Return the closest durable timestamp to the selected receipt reading.

    The field list is the budget module's, because this stamp dates the same
    reading the pace reader dates: one helper decides which field a run's
    observation and both surfaces read it, so they cannot disagree about a
    record that carries only one of them.
    """

    return budget_module.run_observed_stamp(run)


_EXPLICIT_ZONE = re.compile(r"(?:Z|[+-]\d{2}:?\d{2}(?::\d{2})?)$")


def _stated_day(text: str, *, truncated: bool) -> date | None:
    """The calendar day a stamp states, read as a day rather than an instant.

    A ``truncated`` stamp carries the day at its front and whatever follows; a
    stamp that is not truncated must state nothing but the day. Text that
    states no day returns None, so a comparison against it is not made.
    """

    candidate = text[:10] if truncated else text
    if not truncated and len(candidate) > 10:
        return None
    parsed = parse_utc(candidate)
    return parsed.date() if parsed is not None else None


def _parsed_observation(value: str | None) -> datetime | None:
    """Parse a receipt observation stamp without treating malformed text as fresh.

    The stamp must state a zone: a receipt is only fresh against a moment it
    names, so a value without one is refused. A value that is not text is not a
    receipt stamp at all and is refused before any parsing.
    """

    if not value:
        return None
    if not _EXPLICIT_ZONE.search(value):
        return None
    return parse_utc(value)


def _serving_state(
    used_percent: object,
    observed_at: str | None,
    composed_at: str,
) -> str:
    """State only what a measured quota reading supports at composition time."""

    if not isinstance(used_percent, (int, float)) or isinstance(used_percent, bool):
        return UNMEASURED
    observed = _parsed_observation(observed_at)
    composed = _parsed_observation(composed_at)
    if observed is None or composed is None:
        return UNMEASURED
    if composed - observed > QUOTA_READING_STALE_AFTER:
        return STALE_SERVING_STATE
    if used_percent >= 100:
        return EXHAUSTED_SERVING_STATE
    if used_percent >= AT_RISK_USED_PERCENT:
        return AT_RISK_SERVING_STATE
    return AMPLE_SERVING_STATE


def _observation_age_seconds(observed_at: str | None, composed_at: str) -> int | str:
    observed = _parsed_observation(observed_at)
    composed = _parsed_observation(composed_at)
    if observed is None or composed is None:
        return UNMEASURED
    return max(0, int((composed - observed).total_seconds()))


def _backend_from_run(run: Mapping[str, Any]) -> str:
    """Read the configured backend identity from either durable run shape."""

    backend = str(run.get("backend") or "").strip()
    if backend:
        return backend
    agent = run.get("agent")
    if isinstance(agent, Mapping):
        return str(agent.get("backend") or "").strip()
    return ""


def _run_identity_key(run: Mapping[str, Any]) -> tuple[str, str] | str:
    """Join equivalent recorded spellings without merging different models."""
    identity = ledger.normalize_identity(run)
    lane, model_key = identity.get("lane"), identity.get("model_key")
    return (lane, model_key) if lane and model_key else _backend_from_run(run)


def _latest_backend_runs(
    runs: Iterable[Mapping[str, Any]],
) -> dict[tuple[str, str] | str, Mapping[str, Any]]:
    """Keep the newest session-bearing run for each lane-and-model pair."""

    latest: dict[tuple[str, str] | str, Mapping[str, Any]] = {}
    latest_keys: dict[tuple[str, str] | str, tuple[str, str]] = {}
    for run in runs:
        backend = _run_identity_key(run)
        session_id = str(run.get("session_id") or "").strip()
        if not backend or not session_id:
            continue
        ordering = (
            _receipt_observed_at(run) or "",
            str(run.get("run_id") or ""),
        )
        if ordering >= latest_keys.get(backend, ("", "")):
            latest[backend] = run
            latest_keys[backend] = ordering
    return latest


def _quota_readings(receipt: object) -> Mapping[int, object] | object:
    """Read all keyed quota horizons, retaining legacy single-window support."""

    readings = getattr(receipt, "quota_readings", None)
    if readings is not None:
        return readings
    window = getattr(receipt, "quota_window_minutes", None)
    reason = _unmeasured_reason(window)
    if reason is not None:
        return window
    if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
        return rollout_module.Unmeasured.NO_RATE_LIMIT_VALUE
    return {
        window: {
            "window_minutes": window,
            "used_percent": getattr(receipt, "quota_used_percent", None),
            "resets_at": getattr(receipt, "quota_resets_at", None),
        }
    }


def _reading_value(reading: object, key: str) -> object:
    if isinstance(reading, Mapping):
        return reading.get(key)
    return getattr(reading, key, None)


def _measured_or_marker(value: object) -> tuple[object, str | None]:
    reason = _unmeasured_reason(value)
    if reason is not None:
        return "unmeasured", reason
    if value is None:
        return "unmeasured", "no_rate_limit_value"
    return value, None


def _notional_cost_reading(receipt: object) -> tuple[object, str | None]:
    """Serialize the receipt's notional spend and its unmeasured reason.

    The figure is the receipt's own, derived from declared rates in
    ``rollout``; the view never recomputes it.  A marked figure keeps the
    readable absence string in its field and the marker's reason in the
    unmeasured map, so an unpriced lane is distinguishable from a run that
    genuinely cost nothing.  An injected reader that carries no figure
    resolves to the no-model marker rather than fabricating one.
    """
    return _measured_or_marker(
        getattr(
            receipt,
            "notional_cost_usd",
            rollout_module.Unmeasured.NO_MODEL_IDENTIFIER,
        )
    )


def _rate_basis_reading(receipt: object) -> tuple[object, str | None]:
    """Serialize the receipt's rate basis, its date rendered as ISO text."""
    value = getattr(
        receipt, "rate_basis", rollout_module.Unmeasured.NO_MODEL_IDENTIFIER
    )
    reason = _unmeasured_reason(value)
    if reason is not None:
        return "unmeasured", reason
    return {
        "model_identifier": value.model_identifier,
        "input_per_million": value.input_per_million,
        "output_per_million": value.output_per_million,
        "as_of": value.as_of.isoformat(),
    }, None


def _own_lane_figure(readings: object) -> float | None:
    """The figure of the lane's shortest keyed horizon, or ``None``.

    The shortest horizon is the clock that fills first, so it is the lane's
    binding reading. A reading whose keys or figures do not resolve as a
    window and a number yields no figure rather than a guessed one.
    """
    if not isinstance(readings, Mapping) or not readings:
        return None
    keyed: list[tuple[int, float]] = []
    for raw_window, reading in readings.items():
        used = _reading_value(reading, "used_percent")
        if not isinstance(used, (int, float)) or isinstance(used, bool):
            continue
        try:
            length = int(raw_window)
        except (TypeError, ValueError):
            continue
        keyed.append((length, float(used)))
    if not keyed:
        return None
    return min(keyed, key=lambda window: window[0])[1]


def _lane_position(observed_at: str | None) -> staleness_module.Reading:
    """Adapt one lane's observation stamp to the staleness reader's input.

    The reader is asked one thing for this lane -- whether its reading is
    inside its shelf life -- and the observation stamp is the whole of that
    decision.  No figure and no serving state are composed here: the lane's own
    figure is reported from its receipt rows, and where a re-query answers, the
    figure and state shown are the probe adapter's, so anything else built at
    this seam would be discarded unread.
    """
    return staleness_module.Reading(
        used_percent=None,
        observed_at=_parsed_observation(observed_at),
    )


def _declared_probe_reading(
    probe: Mapping[str, Any] | None,
    *,
    command: str | None,
    composed_at: str,
) -> staleness_module.Probe:
    """Bind the lane's own probe to the staleness reader's seam.

    The answer is the reading this view already holds for the lane's command:
    one probe read serves every lane that declares it, so a re-query consults
    the probe the allocation read rather than asking it a second time inside
    the composition.  The command is what ties the probe to the lane, so a
    second declared pool on that same command does not disqualify it: the
    figure a re-query reports is the one the lane's own command answered with,
    and refusing it here would leave every lane of a shared command reporting
    only its stale receipt.  A probe that did not answer, and a reading without
    a figure, are no answer at all -- both leave the lane reporting its own
    reading as unresolved.
    """

    def probe_reading() -> staleness_module.Reading | None:
        if command is None or not isinstance(probe, Mapping):
            return None
        if probe.get("status") != "answered":
            return None
        figure = _own_lane_figure(probe.get("quota_windows"))
        if figure is None:
            return None
        observed = str(probe.get("observed_at") or "")
        return staleness_module.Reading(
            used_percent=figure,
            observed_at=_parsed_observation(observed),
            source="probe",
            serving_state=_serving_state(figure, observed, composed_at),
        )

    return probe_reading


def _quota_rows(
    readings: Mapping[int, object] | object,
    observed_at: str | None,
    composed_at: str,
    *,
    source: str,
    serving_state: str | None = None,
    serving_state_reason: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    reason = _unmeasured_reason(readings)
    if reason is not None:
        return [], reason
    if not isinstance(readings, Mapping) or not readings:
        return [], "no_rate_limit_value"

    rows: list[dict[str, Any]] = []
    for raw_window, reading in sorted(readings.items(), key=lambda item: int(item[0])):
        window = _reading_value(reading, "window_minutes")
        if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
            window = raw_window
        used, used_reason = _measured_or_marker(_reading_value(reading, "used_percent"))
        reset, reset_reason = _measured_or_marker(_reading_value(reading, "resets_at"))
        remaining: object = "unmeasured"
        if isinstance(used, (int, float)) and not isinstance(used, bool):
            remaining = max(0, 100 - used)
        row: dict[str, Any] = {
            "window_minutes": int(window),
            "used_percent": used,
            "remaining_percent": remaining,
            "resets_at": reset,
            "observed_at": observed_at or UNMEASURED,
            "age_seconds": _observation_age_seconds(observed_at, composed_at),
            "source": source,
            "serving_state": (
                _serving_state(used, observed_at, composed_at)
                if serving_state is None
                else serving_state
            ),
        }
        reasons = {
            key: value
            for key, value in (
                ("used_percent", used_reason),
                ("remaining_percent", used_reason),
                ("resets_at", reset_reason),
                ("observed_at", None if observed_at else "no_observation_time"),
                ("age_seconds", None if observed_at else "no_observation_time"),
                (
                    "serving_state",
                    serving_state_reason
                    if serving_state_reason is not None
                    else used_reason
                    if used_reason is not None
                    else "no_observation_time"
                    if _parsed_observation(observed_at) is None
                    else None,
                ),
            )
            if value is not None
        }
        if reasons:
            row["unmeasured"] = reasons
        rows.append(row)
    return rows, None


def _run_budget_probe(
    backend_name: str,
    settings: Mapping[str, Any],
    *,
    cache_path: str | Path | None = None,
    now: datetime | None = None,
) -> Mapping[str, Any] | None:
    return _backends.probe_budget(
        backend_name=backend_name, backend=settings, cache_path=cache_path, now=now
    )


def _cached_path_probe_reader(
    cache_path: str | Path | None,
    *,
    now: datetime | None = None,
) -> Callable[[str, Mapping[str, Any]], Mapping[str, Any] | None]:
    """Bind an account-cache path onto the probe reader's two-argument seam.

    The bound moment fixes the cached stamp's age against the same instant the
    view composes, so a stamped figure's age is deterministic under a pinned
    fixture instead of drifting with wall-clock time.
    """

    def probe_reader(
        backend_name: str, settings: Mapping[str, Any]
    ) -> Mapping[str, Any] | None:
        return _run_budget_probe(backend_name, settings, cache_path=cache_path, now=now)

    return probe_reader


def _owns_account_surface_reading(dialect: _backends.Dialect) -> bool:
    """Whether a dialect reads remaining headroom without the probe exchange.

    The base dialect answers None on both surfaces, so overriding
    ``read_account_surface`` is the declaration that this dialect owns the whole
    read — credential, transport and parse. Inspecting the class is a statement
    about the dialect, not a call into it: declaration never runs the reading.
    """
    return (
        type(dialect).read_account_surface is not _backends.Dialect.read_account_surface
    )


def _declared_probe_command(settings: Mapping[str, Any]) -> tuple[str | None, str]:
    command = str(settings.get("command") or "").strip()
    if not command:
        return None, "backend declares no probe command"
    try:
        dialect = _backends.dialect_for(settings)
        owns_surface = _owns_account_surface_reading(dialect)
        probe = None if owns_surface else dialect.budget_probe(command)
    except (_backends.BackendError, OSError, ValueError) as exc:
        return None, f"dialect declares no quota probe — {exc}"
    if owns_surface:
        return command, "account-surface probe declared"
    if probe is None:
        return None, "dialect declares no quota probe"
    return command, "quota probe declared"


def _cached_probe_reading(
    command: str,
    backend_name: str,
    settings: Mapping[str, Any],
    *,
    reader: Callable[[str, Mapping[str, Any]], Mapping[str, Any] | None],
    observed_at: str,
    cache_seconds: float,
) -> dict[str, Any]:
    moment = _parsed_observation(observed_at) or datetime.now(UTC)
    cache_key = (id(reader), command)
    with _PROBE_CACHE_LOCK:
        cached = _PROBE_CACHE.get(cache_key)
        if cached is not None and cached[0] is reader and cache_seconds > 0:
            age = (moment - cached[1]).total_seconds()
            if 0 <= age <= cache_seconds:
                return {**cached[2], "cached": True}

    try:
        answer = reader(backend_name, settings)
    except Exception as exc:  # noqa: BLE001 - a view survives any probe failure
        observation = {
            "status": "unavailable",
            "observed_at": observed_at,
            "detail": f"probe did not answer — {exc}",
            "quota_windows": {},
            "cached": False,
        }
    else:
        answer_map = answer if isinstance(answer, Mapping) else None
        windows = answer_map.get("quota_windows") if answer_map else None
        observed = observed_at
        provenance: dict[str, Any] = {}
        if answer_map is not None and _backends.ACCOUNT_CACHE_STAMP in answer_map:
            # A cache-sourced reading: the block carries no quota windows, so
            # synthesize its single window from the scalar fields, and observe
            # the reading at the copy's own fetch stamp so the copy's age
            # travels beside the figure instead of being dropped.
            provenance = {
                _backends.ACCOUNT_CACHE_STAMP: answer_map[_backends.ACCOUNT_CACHE_STAMP]
            }
            if answer_map.get("fetch_age_seconds") is not None:
                provenance["fetch_age_seconds"] = answer_map["fetch_age_seconds"]
            stamp = _parsed_observation(str(answer_map[_backends.ACCOUNT_CACHE_STAMP]))
            if stamp is not None:
                observed = str(answer_map[_backends.ACCOUNT_CACHE_STAMP])
            if windows is None and answer_map.get("headroom") == "known":
                window_minutes = answer_map.get("rate_limit_period_minutes")
                used = answer_map.get("utilisation_pct")
                resets_at = answer_map.get("resets_at")
                if (
                    isinstance(window_minutes, int)
                    and not isinstance(window_minutes, bool)
                    and window_minutes > 0
                    and isinstance(used, (int, float))
                    and not isinstance(used, bool)
                    and resets_at is not None
                ):
                    windows = {
                        window_minutes: {
                            "window_minutes": window_minutes,
                            "used_percent": used,
                            "resets_at": resets_at,
                        }
                    }
        if isinstance(windows, Mapping) and windows:
            observation = {
                "status": "answered",
                "observed_at": observed,
                "detail": str(answer_map.get("detail") or "quota probe answered")
                if answer_map
                else "quota probe answered",
                "quota_windows": windows,
                "cached": False,
                **provenance,
            }
        else:
            detail = (
                str(answer_map.get("detail") or "probe returned no quota windows")
                if answer_map
                else "probe returned no result"
            )
            observation = {
                "status": "unavailable",
                "observed_at": observed_at,
                "detail": f"probe did not answer — {detail}",
                "quota_windows": {},
                "cached": False,
            }

    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE[cache_key] = (reader, moment, observation)
    return observation


def _reset_moment(value: object) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    return _parsed_observation(str(value)) if isinstance(value, str) else None


def _quota_signature(
    readings: Mapping[int, object] | object,
) -> dict[int, datetime] | None:
    if not isinstance(readings, Mapping) or not readings:
        return None
    signature: dict[int, datetime] = {}
    for raw_window, reading in readings.items():
        window = _reading_value(reading, "window_minutes")
        if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
            window = raw_window
        try:
            window_minutes = int(window)
        except (TypeError, ValueError):
            return None
        reset = _reset_moment(_reading_value(reading, "resets_at"))
        if window_minutes <= 0 or reset is None:
            return None
        signature[window_minutes] = reset
    return signature


def _probe_describes_receipt(
    probe_readings: Mapping[int, object] | object,
    receipt_readings: Mapping[int, object] | object,
) -> bool:
    """Require both window lengths and reset schedules to identify one quota."""

    probe_signature = _quota_signature(probe_readings)
    receipt_signature = _quota_signature(receipt_readings)
    return probe_signature is not None and probe_signature == receipt_signature


def _declared_budget_group(settings: Mapping[str, Any]) -> str | None:
    """Return the declared budget group naming this backend, or ``None``.

    A group names by configuration the backends that draw on the same account
    quota.  Identical probe windows or reset times can never serve this role:
    two backends probed identically prove only that they were probed the same
    way, never that they share a budget.  An unset or empty value leaves the
    backend ungrouped, its singleton membership carrying nothing.
    """
    value = settings.get("budget_group")
    if not isinstance(value, str):
        return None
    pool = value.strip()
    return pool or None


def _command_groups(
    command: str,
    command_by_backend: Mapping[str, str | None],
    group_by_backend: Mapping[str, str | None],
) -> set[str | None]:
    """Declared budget groups among the backends that all run one command."""
    return {
        group_by_backend.get(backend_name)
        for backend_name, declared in command_by_backend.items()
        if declared == command
    }


def _probe_is_lane_owned(
    command: str,
    lane_group: str | None,
    command_by_backend: Mapping[str, str | None],
    group_by_backend: Mapping[str, str | None],
) -> bool:
    """Whether the lane may carry a command's probe reading as its own.

    The account probe is one shared reading wherever the same command runs, so
    carrying it as owned requires every backend that declares that command to
    declare the same budget group as the lane.  Where no group is declared
    anywhere the single-account default stands: an undeclared grouping proves
    nothing about ownership, so no borrowing is asserted against it.
    Any divergence in declared groups — an ungrouped sibling beside a grouped
    lane, or two distinct groups — means the reading belongs to an account
    this lane is not declared to share, and the figure must not be shown as
    the lane's own.
    """
    groups = _command_groups(command, command_by_backend, group_by_backend)
    if len(groups) == 1:
        single = next(iter(groups))
        return single is None or single == lane_group
    return lane_group is not None and groups == {lane_group}


def _lane_document_fields(
    settings: Mapping[str, Any], composition_time: str
) -> dict[str, Any]:
    """Return the declared lane document's reading for one lanes-view row."""
    declared = settings.get("lane_document")
    if not declared:
        return {}
    observed = _parsed_observation(composition_time)
    report = lane_document_module.read_lane_document_file(declared, now=observed)
    answered = not report.get("malformed") and any(
        report.get(name) != lane_document_module.UNKNOWN
        for name in ("state", "headroom", "observed_at", "admission_headroom")
    )
    detail = str(report.get("detail") or "").strip()
    return {
        "lane_document": str(declared),
        "lane_state": report["state"],
        "lane_observed_at": report["observed_at"],
        "lane_age_seconds": report["age_seconds"],
        "lane_stale": report["stale"],
        "lane_detail": detail,
        "headroom": report["headroom"],
        "engine_headroom": report["engine_headroom"],
        "admission_headroom": report["admission_headroom"],
        "router_generation_gate": report["router_generation_gate"],
        "admission_verdict": report["admission_verdict"],
        "admission_reason": report["admission_reason"],
        "lane_probe_status": "answered" if answered else "unavailable",
        "lane_probe_detail": detail or "lane document answered",
    }


def _attach_lane_document(
    lane: dict[str, Any], fields: Mapping[str, Any]
) -> dict[str, Any]:
    """Attach a lane reading and let it answer an otherwise absent probe."""
    if not fields:
        return lane
    lane.update(fields)
    if lane.get("probe_status") == "not_declared":
        lane["probe_status"] = fields["lane_probe_status"]
        lane["probe_detail"] = fields["lane_probe_detail"]
    return lane


def _session_lane_share(session: str, moment: datetime) -> dict[str, Any]:
    """The calling session's published lane share and the document's vintage.

    The share is read through the same function a dispatch refusal quotes, so a
    coordinator reading the lane and a dispatch the lane refused cannot disagree
    about one number. ``live_runs`` and the staleness marker come from that same
    document: a session the router has not listed reads ``unknown`` rather than
    zero, and a document past its own suggested shelf life reads stale beside
    the age that disqualifies it.
    """
    from reckon.crew import obligations as obligations_module
    from reckon.crew import paid_lanes

    path = paid_lanes.local_lane_path()
    # One read of the document: the report this view quotes and the admission
    # row beside it come from the same parse, so they cannot describe two
    # vintages of a file the lane rewrites under them.
    reading = lane_document_module.read_lane_document_with_admission(path, now=moment)
    report = reading["report"]
    row = lane_document_module.session_admission_row(reading["admission"], session)
    live_runs = lane_document_module.UNKNOWN
    if row is not None:
        published = row.get(lane_document_module.SESSION_LIVE_RUNS_KEY)
        if published is not None:
            live_runs = published
    return {
        "session": session,
        "worker_slots": obligations_module._published_worker_slots(session),
        "live_runs": live_runs,
        "observed_at": report["observed_at"],
        "age_seconds": report["age_seconds"],
        "shelf_life_seconds": report["shelf_life_seconds"],
        "stale": report["stale"],
        "detail": report["detail"],
    }


def crew_lanes_view(
    config: Mapping[str, Any],
    runs: Iterable[Mapping[str, Any]],
    *,
    session: str | None = None,
    receipt_reader: Callable[[str], object] | None = None,
    probe_reader: Callable[[str, Mapping[str, Any]], Mapping[str, Any] | None]
    | None = None,
    composed_at: str | None = None,
    account_cache_path: str | Path | None = None,
) -> dict[str, Any]:
    """Compose endpoint availability without selecting or ranking a backend.

    Each lane carries its declared ``budget_group``.  A declared local lane
    document contributes its gate-aware headroom and admission verdict.  An
    otherwise absent probe reports that document's answer instead of hiding
    the reading as ``not_declared``.  An account probe reading is
    adopted as the lane's own only when every backend declaring that probe's
    command declares the same budget group; otherwise the lane keeps its own
    receipt reading, and a lane with no reading of its own renders ``borrowed``
    rather than carrying the shared figure.  The top-level ``budget_groups``
    map groups backends by the declared key alone, never by shared window or
    reset times.  When ``session`` is given the view also carries that
    session's published admission share, its live-run count and the local lane
    document's ``observed_at``, with a document past its own shelf life marked
    stale; that block is the one carrier of these figures: the directory and
    the ready-set views copy none of them.
    """

    composition_time = composed_at or datetime.now(UTC).isoformat().replace(
        "+00:00", "Z"
    )
    # One moment serves the whole composition, so a shelf-life comparison and a
    # probe stamp's age resolve against the same instant and cannot disagree.
    composition_moment = _parsed_observation(composition_time) or datetime.now(UTC)
    latest = _latest_backend_runs(runs)
    backend_config = config.get("backends")
    configured = backend_config if isinstance(backend_config, Mapping) else {}
    if probe_reader is not None:
        read_probe = probe_reader
    else:
        # The default probe reader consults the on-disk account cache only when
        # the view is handed its path; an injected reader keeps its own seam.
        # The cached stamp's age resolves against the composition instant so a
        # pinned fixture and a determined fetch age stay in the same frame.
        read_probe = (
            _cached_path_probe_reader(account_cache_path, now=composition_moment)
            if account_cache_path is not None
            else _run_budget_probe
        )
    cache_seconds = float(
        budget_module.policy(config).get("availability_probe_cache_seconds", 0)
    )
    command_by_backend: dict[str, str | None] = {}
    probe_detail_by_backend: dict[str, str] = {}
    probe_by_command: dict[str, dict[str, Any]] = {}
    group_by_backend: dict[str, str | None] = {}
    for backend, settings_value in sorted(
        configured.items(), key=lambda item: str(item[0])
    ):
        backend_name = str(backend)
        settings = settings_value if isinstance(settings_value, Mapping) else {}
        group_by_backend[backend_name] = _declared_budget_group(settings)
        if ledger.is_unmetered_backend(backend_name):
            continue
        command, detail = _declared_probe_command(settings)
        command_by_backend[backend_name] = command
        probe_detail_by_backend[backend_name] = detail
        if command is not None and command not in probe_by_command:
            probe_by_command[command] = _cached_probe_reading(
                command,
                backend_name,
                settings,
                reader=read_probe,
                observed_at=composition_time,
                cache_seconds=cache_seconds,
            )
    budget_groups: dict[str, list[str]] = {}
    for backend_name, group in sorted(group_by_backend.items()):
        if group is not None:
            budget_groups.setdefault(group, []).append(backend_name)
    lanes: list[dict[str, Any]] = []

    for backend, settings_value in sorted(
        configured.items(), key=lambda item: str(item[0])
    ):
        backend_name = str(backend)
        settings = settings_value if isinstance(settings_value, Mapping) else {}
        lane_document_fields = _lane_document_fields(settings, composition_time)
        run = latest.get(_run_identity_key({**settings, "backend": backend_name}))
        if run is None:
            lanes.append(
                _attach_lane_document(
                    {
                        "backend": backend_name,
                        "alias": settings.get("alias"),
                        "model": settings.get("model"),
                        "budget_group": group_by_backend.get(backend_name),
                        "receipt_state": "unused",
                        "observed_at": "unmeasured",
                        "effective_context_window": "unmeasured",
                        "quota_windows": [],
                        "unmeasured": {
                            "observed_at": "unused",
                            "effective_context_window": "unused",
                            "quota_windows": "unused",
                        },
                        "quota_source": UNMEASURED,
                        "probe_status": (
                            probe_by_command[command_by_backend[backend_name]]["status"]
                            if command_by_backend.get(backend_name) is not None
                            else "not_declared"
                        ),
                    },
                    lane_document_fields,
                )
            )
            continue

        session_id = str(run.get("session_id"))
        if ledger.is_unmetered_backend(backend_name):
            lanes.append(
                _attach_lane_document(
                    {
                        "backend": backend_name,
                        "alias": settings.get("alias"),
                        "model": settings.get("model"),
                        "budget_group": group_by_backend.get(backend_name),
                        "receipt_state": "unmetered",
                        "observed_at": UNMEASURED,
                        "effective_context_window": UNMEASURED,
                        "quota_windows": [],
                        "unmeasured": {
                            "receipt": "unmetered",
                            "observed_at": "unmetered",
                            "effective_context_window": "unmetered",
                            "quota_windows": "unmetered",
                        },
                        "quota_source": UNMEASURED,
                        "probe_status": "not_declared",
                    },
                    lane_document_fields,
                )
            )
            continue

        # The served model passes through from the backend configuration the
        # view already holds, so the notional figure resolves without any new
        # identity lookup.  An injected reader keeps its one-argument seam; only
        # the production reader prices the receipt.
        if receipt_reader is not None:
            receipt = receipt_reader(session_id)
        else:
            receipt = rollout_module.read_rollout_receipt(
                session_id,
                model_identifier=str(settings.get("model") or "").strip() or None,
            )
        observed_at = _receipt_observed_at(run)
        context_value, context_reason = _measured_or_marker(
            getattr(receipt, "model_context_window", None)
        )
        readings = _quota_readings(receipt)
        receipt_reason = _unmeasured_reason(
            getattr(receipt, "model_context_window", None)
        )
        if receipt_reason not in {"missing_rollout", "unreadable_rollout"}:
            receipt_reason = _unmeasured_reason(readings)
        unreadable = receipt_reason in {"missing_rollout", "unreadable_rollout"}
        receipt_observed_at = None if unreadable else observed_at
        selected_readings = readings
        selected_observed_at = receipt_observed_at
        quota_source = "receipt"
        command = command_by_backend.get(backend_name)
        probe = probe_by_command.get(command) if command is not None else None
        lane_group = group_by_backend.get(backend_name)
        borrowed = False
        if probe is None:
            probe_status = "not_declared"
            probe_detail = probe_detail_by_backend.get(
                backend_name, "dialect declares no quota probe"
            )
            probe_cached = False
        elif probe["status"] != "answered":
            probe_status = "unavailable"
            probe_detail = str(probe["detail"])
            probe_cached = bool(probe["cached"])
        elif _probe_describes_receipt(probe["quota_windows"], readings):
            if _probe_is_lane_owned(
                command, lane_group, command_by_backend, group_by_backend
            ):
                probe_status = "answered"
                probe_detail = str(probe["detail"])
                probe_cached = bool(probe["cached"])
                selected_readings = probe["quota_windows"]
                selected_observed_at = str(probe["observed_at"])
                quota_source = "probe"
            else:
                # The probe matched and is shared with a sibling in a different
                # declared pool, so its reading belongs to an account this lane
                # is not declared to draw on.  Keep the lane's own measurement
                # rather than adopting a figure it does not own.
                probe_status = "answered"
                probe_detail = (
                    "probe answered, but its command is shared with a pool this lane "
                    "does not declare, so the probe reading is not adopted"
                )
                probe_cached = bool(probe["cached"])
        else:
            probe_status = "unmatched"
            probe_cached = bool(probe["cached"])
            if not (isinstance(readings, Mapping) and readings) and not (
                _probe_is_lane_owned(
                    command, lane_group, command_by_backend, group_by_backend
                )
            ):
                # The only figure this lane could show is the shared account
                # probe, and the declared pools put that account outside this
                # lane's group: render borrowed rather than carrying a sibling's
                # number as its own.
                probe_detail = (
                    "probe answered, but its command is shared with a pool this lane "
                    "does not declare, and this lane has no reading of its own"
                )
                borrowed = True
            else:
                probe_detail = (
                    "probe answered, but its quota windows do not match this lane's "
                    "receipt"
                )
        # A reading older than its configured shelf life is not reported as a
        # position: the lane's probe is asked for a fresh figure and the fresh
        # figure is what the lane shows.  The probe consulted is the reading
        # this composition already holds for the lane's command, so the answer
        # costs no second probe invocation however many lanes draw on it.
        requeried = False
        requery_failed = False
        if isinstance(selected_readings, Mapping) and selected_readings:
            reported = staleness_module.resolve_configured_reading(
                _lane_position(selected_observed_at),
                probe=_declared_probe_reading(
                    probe,
                    command=command,
                    composed_at=composition_time,
                ),
                config=config,
                now=composition_moment,
            )
            if reported.requeried:
                requeried = True
                if isinstance(probe, Mapping) and (
                    reported.serving_state != staleness_module.SERVING_STATE_UNKNOWN
                ):
                    # The probe's rows are now the lane's rows, so the lane's
                    # probe fields travel with them: a row showing the probe's
                    # fresh figures under the probe's source while still
                    # reporting the probe unmatched would contradict itself,
                    # and the stale row it replaces must not be described
                    # either.
                    probe_status = "answered"
                    probe_detail = str(probe["detail"])
                    selected_readings = probe["quota_windows"]
                    selected_observed_at = str(probe["observed_at"])
                    quota_source = "probe"
                else:
                    # Nothing could answer for this lane.  The old figure is
                    # kept with the age that disqualifies it and a serving
                    # state of unknown, so the failure reads as neither
                    # headroom nor exhaustion.
                    requery_failed = True
        quota_rows, quota_reason = _quota_rows(
            selected_readings,
            selected_observed_at,
            composition_time,
            source=quota_source,
            serving_state=(
                staleness_module.SERVING_STATE_UNKNOWN if requery_failed else None
            ),
            serving_state_reason="requery_did_not_answer" if requery_failed else None,
        )
        if borrowed:
            quota_reason = "shared_command_probe_not_owned"
        notional_cost, notional_reason = _notional_cost_reading(receipt)
        basis, basis_reason = _rate_basis_reading(receipt)
        lane: dict[str, Any] = {
            "backend": backend_name,
            "alias": settings.get("alias"),
            "model": settings.get("model"),
            "budget_group": lane_group,
            "receipt_state": "unreadable" if unreadable else "readable",
            "observed_at": selected_observed_at or UNMEASURED,
            "effective_context_window": context_value,
            "quota_windows": quota_rows,
            "quota_source": (
                quota_source if quota_rows else BORROWED if borrowed else UNMEASURED
            ),
            "probe_status": probe_status,
            "probe_detail": probe_detail,
            "probe_cached": probe_cached,
            "requeried": requeried,
            "notional_cost_usd": notional_cost,
            "rate_basis": basis,
        }
        if quota_source == "probe" and isinstance(probe, Mapping):
            # A probe figure is shown as the lane's own, so the reading's
            # provenance travels with it: the account-cache stamp and its fetch
            # age sit beside the figure the lane now renders.
            fetch_age = probe.get("fetch_age_seconds")
            fetch_stamp = probe.get(_backends.ACCOUNT_CACHE_STAMP)
            if fetch_age is not None:
                lane["probe_fetch_age_seconds"] = fetch_age
            if fetch_stamp is not None:
                lane["probe_fetch_stamp"] = fetch_stamp
        unmeasured = {
            key: value
            for key, value in (
                ("receipt", receipt_reason if unreadable else None),
                (
                    "observed_at",
                    "no_receipt_observation"
                    if unreadable
                    else None
                    if receipt_observed_at
                    else "no_observation_time",
                ),
                ("effective_context_window", context_reason),
                ("quota_windows", quota_reason),
                ("notional_cost_usd", notional_reason),
                ("rate_basis", basis_reason),
            )
            if value is not None
        }
        if unmeasured:
            lane["unmeasured"] = unmeasured
        lanes.append(_attach_lane_document(lane, lane_document_fields))

    view: dict[str, Any] = {
        "composed_at": composition_time,
        "lanes": [ledger.normalize_identity(lane) for lane in lanes],
        "budget_groups": budget_groups,
    }
    if session:
        view["session_share"] = _session_lane_share(session, composition_moment)
    return view


def sprint_metrics(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarise live sprint-member lifecycle state without storing it."""

    rows = [item for item in items if isinstance(item, dict)]
    counts: dict[str, int] = {}
    current_work: list[dict[str, Any]] = []
    implementations: list[float] = []
    for item in rows:
        status = str(item.get("effective_status") or item.get("status") or "pending")
        counts[status] = counts.get(status, 0) + 1
        impl = float(item.get("impl", 0.0) or 0.0)
        implementations.append(impl)
        if status not in TERMINAL_STATUSES and 0.0 < impl < 1.0:
            current_work.append(
                {
                    key: item[key]
                    for key in ("slug", "title", "effective_status", "impl")
                    if item.get(key) is not None
                }
            )
    return {
        "item_count": len(rows),
        "by_effective_status": counts,
        "mean_impl": round(sum(implementations) / len(rows), 4) if rows else 0.0,
        "current_work": current_work,
    }


def sprint_state_view(roadmap: dict[str, Any]) -> list[dict[str, Any]]:
    """Project roadmap-owned sprint facts for transport to composed clients."""

    fields = (
        "id",
        "ref",
        "derived_state",
        "state_drift",
        "implementation_pct",
        "blocked",
    )
    view = []
    for sprint in roadmap.get("sprints", []):
        if not isinstance(sprint, dict) or not sprint.get("id"):
            continue
        row = {key: sprint[key] for key in fields if key in sprint}
        # Runs in flight are counted; interrupted runs are listed apart because
        # they need a decision rather than patience. Both keys are always
        # present, so a sprint with neither reports an empty list instead of
        # leaving a reader unable to tell an empty list from an omitted key.
        row["in_flight"] = list(sprint.get("in_flight") or [])
        row["interrupted"] = list(sprint.get("interrupted") or [])
        view.append(row)
    return view


def _row_live_run(row: Mapping[str, Any]) -> str | None:
    """The run id sitting on one ready row, or ``None`` when the row is idle.

    A section row carries its runs in ``runs`` and a plan row carries its own in
    ``in_flight``; both are the classified rows the live partition already gave
    the plan, so this reads the run rather than looking for a pointer again.
    """

    for key in ("runs", "in_flight"):
        candidates = row.get(key)
        if not isinstance(candidates, Sequence) or isinstance(candidates, str):
            continue
        for candidate in candidates:
            if isinstance(candidate, Mapping) and candidate.get("run_id"):
                return str(candidate["run_id"])
    return None


def ready_set_view(
    roadmap: dict[str, Any],
    *,
    coordinators: Mapping[str, Mapping[str, Any]] | None = None,
    ready_idle: bool = False,
    limit: int | None = None,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Project the canonical roadmap's ready rows for composed clients.

    Every row names its live run (or none), its coordinator and recorded
    ``plan-owner``, and whether it sits on the critical path. ``ready_idle``
    filters the rows to those with no live run — the set a coordinator is
    looking for when a lane is idle — and keeps the view's own paging, so the
    filtered answer is a page of one more view rather than a second view.

    ``coordinators`` takes the crew's plan-coordinator rows; a caller that
    passes none reports each row with no coordinator rather than deriving one
    here, so the crew's derivation remains the only statement of who owns a
    plan.
    """

    coordinators = coordinators or {}
    critical = roadmap.get("critical_path") or {}
    critical_sections = {
        str(ref) for ref in critical.get("sections") or [] if str(ref).strip()
    }
    critical_plans = {
        str(slug) for slug in critical.get("plans") or [] if str(slug).strip()
    }
    readiness_by_slug = {
        str(row.get("slug")): row
        for row in roadmap.get("ready_now", [])
        if isinstance(row, dict) and row.get("slug")
    }
    ready = []
    for summary in roadmap.get("immediate_roadmap", []):
        if not isinstance(summary, dict):
            continue
        row = dict(summary)
        readiness = readiness_by_slug.get(str(row.get("slug")), {})
        for key in (
            "section_readiness",
            "ready_sections",
            "blocked_sections",
            "section_attempts",
        ):
            if key in readiness:
                row[key] = readiness[key]
        slug = str(row.get("slug") or "")
        plan_slug = slug.partition("#")[0]
        owner_row = coordinators.get(plan_slug) or {}
        row["live_run"] = _row_live_run(row)
        row["coordinator"] = owner_row.get("coordinator")
        row["plan_owner"] = str(owner_row.get("plan_owner") or "")
        row["critical_path"] = slug in critical_sections or plan_slug in critical_plans
        if ready_idle and (row["live_run"] or row.get("ready") is False):
            continue
        ready.append(row)
    closable = []
    for row in roadmap.get("pending_work", []):
        if not isinstance(row, dict) or str(row.get("readiness") or "") != "closable":
            continue
        owner_row = coordinators.get(str(row.get("slug"))) or {}
        closable.append(
            {
                "plan": str(row.get("slug") or ""),
                "title": row.get("title") or row.get("slug"),
                "plan_owner": str(owner_row.get("plan_owner") or ""),
                "coordinator": owner_row.get("coordinator"),
                "closure_blockers": list(row.get("closure_blockers") or []),
            }
        )
    # An unpaged call keeps the whole set, so the view a surface already reads is
    # not silently cut to one page; a caller that asks for a page gets the
    # cursor paging every other view answers with.
    if limit is None and cursor is None:
        page = ready
        pagination = {"count": len(ready), "total": len(ready), "next_cursor": None}
    else:
        page, pagination = paginate(ready, cursor=cursor, limit=limit)
    return {
        "project": roadmap.get("project"),
        "ready": page,
        "ready_idle": ready_idle,
        "closable": closable,
        "pagination": pagination,
        "review": roadmap.get("review"),
        "sprints": sprint_state_view(roadmap),
        "endpoints": roadmap.get("endpoints", []),
    }


#: The row types the metadata index inventories, so an agent read lists the
#: same documents the served surface paints.
_INDEXED_INVENTORY_TYPES = frozenset({"plan", "research", "evidence"})


def index_discovery(
    docs_dir: Path,
    project: str,
    state_root: Path | None,
) -> dict[str, Any]:
    """Build the list-level discovery payload from the persisted metadata index.

    A reader answered through ``discover_plans`` walks every tree it touches and
    parses every plan file, in its own process, cold on each restart. The index
    the served process persists already carries the list-level facts — which
    documents exist and their slug, href, type, title, status, sprint and stamps
    — so an agent read takes those from it and derives only the project's own
    state: the sprints, milestones, blockers and timeline held in the project
    state document. No plan file is opened, and the heavier per-document state
    belongs to a read of that document.
    """

    from reckon import metadata_index

    # This process runs no change watch, so the rows are revalidated by stat on
    # every call: a long-lived reader must see a later edit, and the re-stat
    # re-parses only the files whose identity moved.
    rows = metadata_index.index_rows(docs_dir, project, revalidate=True)
    inventory = [
        _indexed_item(row)
        for row in rows
        if str(row.get("type") or "") in _INDEXED_INVENTORY_TYPES
    ]
    (
        sprints,
        milestones,
        blockers,
        timeline,
        active_sprint_id,
        north_stars,
        resource_versions,
        source_format,
    ) = _project_state_lists(docs_dir, project, state_root)

    # A sprint a plan names but the state document does not carry still lists,
    # matching the derived payload's stub instead of dropping the plan's row.
    known = {
        str(sprint.get("id"))
        for sprint in sprints
        if isinstance(sprint, dict) and sprint.get("id")
    }
    referenced = {str(item.get("sprint")) for item in inventory if item.get("sprint")}
    for sprint_id in sorted(referenced - known):
        sprints.append(
            {
                "id": sprint_id,
                "theme": f"Sprint {sprint_id}",
                "description": "Auto-synthesized from plan inventory",
                "status": "planned",
                "items": [],
            }
        )

    from reckon.serve import _derive_lifecycle

    inventory, sprints = _derive_lifecycle(project, inventory, sprints, blockers)
    return {
        "inventory": inventory,
        "sprints": sprints,
        "milestones": milestones,
        "blockers": blockers,
        "timeline": timeline,
        "active_sprint_id": active_sprint_id,
        "north_stars": north_stars,
        "source_format": source_format,
        "resource_versions": resource_versions,
    }


def _indexed_item(row: Mapping[str, Any]) -> dict[str, Any]:
    """Return one index row in the item shape a discovery reader consumes."""

    artifact_type = str(row.get("type") or "")
    return {
        "slug": row.get("slug"),
        "href": row.get("href"),
        "type": artifact_type,
        "title": row.get("title") or row.get("slug"),
        "status": row.get("status") or ("draft" if artifact_type == "plan" else ""),
        "sprint": row.get("sprint") or None,
        "archived": row.get("archived") or "",
        "created": row.get("created"),
        "edited": row.get("edited"),
    }


def _project_state_lists(
    docs_dir: Path,
    project: str,
    state_root: Path | None,
) -> tuple[list, list, list, list, Any, list, dict, str]:
    """Return the project's own resource lists and their source format."""

    from reckon.project_state import compose_project_state, project_state_mode

    if project_state_mode(docs_dir).format == "distributed":
        composed = compose_project_state(docs_dir, project)
        return (
            list(composed.get("sprints") or []),
            list(composed.get("milestones") or []),
            list(composed.get("blockers") or []),
            list(composed.get("timeline") or []),
            composed.get("active_sprint_id"),
            list(composed.get("north_stars") or []),
            dict(composed.get("resource_versions") or {}),
            "distributed",
        )

    sprints: list = []
    milestones: list = []
    blockers: list = []
    timeline: list = []
    active_sprint_id = None
    north_stars: list = []
    if state_root is not None:
        state_file = state_root / project / "index.json"
        if state_file.is_file():
            try:
                envelope = json.loads(state_file.read_text())
                data = envelope.get("data", {}) if isinstance(envelope, dict) else {}
                sprints = list(data.get("sprints", []))
                milestones = list(data.get("milestones", []))
                blockers = list(data.get("blockers", []))
                timeline = list(data.get("timeline", []))
                active_sprint_id = data.get("active_sprint_id")
                north_stars = list(data.get("north_stars", []))
            except (OSError, json.JSONDecodeError):
                pass
    return (
        sprints,
        milestones,
        blockers,
        timeline,
        active_sprint_id,
        north_stars,
        {},
        "legacy-index",
    )


def compose_review(
    review: dict[str, Any],
    inventory: list[dict[str, Any]],
    sprints: list[dict[str, Any]],
    project: str,
    project_resources: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Join a stored review to current project state."""

    from copy import deepcopy

    from reckon._schema import parse_plan_ref

    plans = {
        str(item.get("slug")): item
        for item in inventory
        if isinstance(item, dict)
        and item.get("type", "plan") == "plan"
        and item.get("slug")
    }
    resources: dict[tuple[str, str], dict[str, Any]] = {
        ("plan", slug): item for slug, item in plans.items()
    }
    resource_groups = project_resources or {}
    for kind, rows in (
        ("sprint", sprints),
        ("milestone", resource_groups.get("milestones") or []),
        ("blocker", resource_groups.get("blockers") or []),
    ):
        resources.update(
            {
                (kind, str(item.get("id"))): item
                for item in rows
                if isinstance(item, dict) and item.get("id")
            }
        )
    resources[("project", project)] = {"id": project, "status": "active"}

    def subject_row(subject: dict[str, Any]) -> dict[str, Any] | None:
        kind = str(subject.get("kind") or "")
        subject_id = str(subject.get("id") or "")
        if kind == "plan":
            ref = parse_plan_ref(subject_id)
            if ref is None or ref.is_external(project):
                return None
            subject_id = ref.slug
        return resources.get((kind, subject_id))

    def action_satisfied(verb: str, status: str) -> bool:
        if verb == "close":
            return status in TERMINAL_STATUSES
        if verb == "reopen":
            return bool(status) and status not in TERMINAL_STATUSES
        if verb == "resolve":
            return status in {*TERMINAL_STATUSES, "resolved", "closed"}
        return False

    composed = deepcopy(review)
    reviewed_at = str(composed.get("reviewed_at") or "")
    findings = []
    for finding in composed.get("findings") or []:
        row = dict(finding)
        subject = row.get("subject") if isinstance(row.get("subject"), dict) else {}
        live = subject_row(subject)
        status = str((live or {}).get("status") or "")
        checked_at = str(row.get("checked_at") or "")
        changed_at = str((live or {}).get("modified") or (live or {}).get("last") or "")
        changed_day = _stated_day(changed_at, truncated=True)
        checked_day = _stated_day(checked_at, truncated=False)
        moved = bool(
            changed_at
            and changed_day is not None
            and checked_day is not None
            and changed_day > checked_day
        )
        row.update(
            {
                "subject_found": live is not None,
                "subject_status": status,
                "stale": moved and not bool(row.get("resolved_at")),
                "current": bool(live)
                and not row.get("resolved_at")
                and not moved
                and not action_satisfied(
                    str((row.get("recommended_action") or {}).get("verb") or ""),
                    status,
                ),
            }
        )
        findings.append(row)
    composed["findings"] = findings

    priority = []
    ranked_sprints: list[str] = []
    stored_priority = sorted(
        (row for row in composed.get("priority") or [] if isinstance(row, dict)),
        key=lambda row: (int(row.get("rank", 10**6)), str(row.get("ref") or "")),
    )
    for stored in stored_priority:
        row = dict(stored)
        ref = parse_plan_ref(str(row.get("ref") or ""))
        live = None if ref is None or ref.is_external(project) else plans.get(ref.slug)
        status = str((live or {}).get("status") or "")
        effective = str((live or {}).get("effective_status") or status)
        sprint = (live or {}).get("sprint")
        landed = effective in TERMINAL_STATUSES
        modified = str((live or {}).get("modified") or (live or {}).get("last") or "")
        modified_day = _stated_day(modified, truncated=True)
        reviewed_day = _stated_day(reviewed_at, truncated=True)
        moved = bool(
            modified
            and reviewed_at
            and modified_day is not None
            and reviewed_day is not None
            and modified_day > reviewed_day
        )
        row.update(
            {
                "status": status,
                "effective_status": effective,
                "impl": float((live or {}).get("impl", 0.0) or 0.0),
                "sprint": sprint,
                "landed": landed,
                "stale": moved and not landed,
            }
        )
        if sprint and sprint not in ranked_sprints:
            ranked_sprints.append(str(sprint))
        priority.append(row)
    composed["priority"] = priority
    open_sprints = sorted(
        (
            str(sprint.get("id"))
            for sprint in sprints
            if isinstance(sprint, dict)
            and sprint.get("id")
            and str(sprint.get("status") or "planned") not in TERMINAL_STATUSES
        ),
        key=_natural_identifier_key,
    )
    composed["sprint_order"] = ranked_sprints + [
        sprint_id for sprint_id in open_sprints if sprint_id not in ranked_sprints
    ]
    return composed


def load_composed_review(
    docs_dir: Path,
    project: str,
    inventory: list[dict[str, Any]],
    sprints: list[dict[str, Any]],
    project_resources: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, int | None]:
    """Read and compose the optional review singleton through one shared path."""

    from reckon.project_state import ProjectStateError, read_resource, resource_path

    if not resource_path(docs_dir, project, "review", "review").is_file():
        return None, None
    try:
        review, version = read_resource(docs_dir, project, "review", "review")
    except (OSError, ProjectStateError, ValueError):
        return None, None
    return (
        compose_review(review, inventory, sprints, project, project_resources),
        version,
    )


def _run_row(
    pointer: Mapping[str, Any],
    *,
    classification: str = "",
    process_alive: bool | None = None,
) -> dict[str, Any]:
    """Project one live pointer's identity, target and classification onto a row.

    The classification travels with the row rather than being left to the
    reader, because the row is what a section reports about the work sitting on
    it: a row whose classification a reader derived again would be a second
    reading of the same record, and two readings is how one run came to look
    interrupted in the roadmap and running elsewhere.
    """

    node = pointer.get("node")
    node = node if isinstance(node, dict) else {}
    identity = ledger.normalize_identity(pointer)
    return {
        **{key: identity[key] for key in ("lane", "model_key") if key in identity},
        "run_id": str(pointer.get("run_id") or ""),
        "member": str(pointer.get("member") or ""),
        "section": str(node.get("section") or ""),
        "classification": classification,
        "process_alive": process_alive,
        "started_at": str(pointer.get("created_at") or ""),
    }


def _run_target_plan(pointer: Mapping[str, Any]) -> str:
    """Return the plan a live pointer targets, or "" when it names none."""

    node = pointer.get("node")
    node = node if isinstance(node, dict) else {}
    return str(node.get("plan") or "").strip()


def _attempt_inputs(
    project: str, root: str | Path | None, pointers: list[dict[str, Any]] | None
) -> (
    tuple[
        list[Any],
        tuple[str, int, int, int] | None,
        tuple[tuple[str, int, int], ...],
        str | None,
    ]
    | None
):
    """Stamp the ledger index, newest run, and live-pointer names and times."""
    from reckon.crew import runs

    try:
        newest = max(
            (ledger.ledger_path(project, root).parent / "runs").glob("*.json"),
            default=None,
        )
        newest_stamp = None
        if newest is not None:
            info = newest.stat()
            newest_stamp = (
                newest.name,
                info.st_mtime_ns,
                info.st_ctime_ns,
                info.st_size,
            )
        live = []
        for path in sorted(runs.live_dir().glob("*.json")):
            info = path.stat()
            live.append((path.name, info.st_mtime_ns, info.st_size))
        supplied = (
            json.dumps(pointers, sort_keys=True, default=str)
            if pointers is not None
            else None
        )
        return (
            ledger.index_state_stamp(project, root),
            newest_stamp,
            tuple(live),
            supplied,
        )
    except OSError:
        return None


def _attempt_state(stamp: Any) -> Any:
    """The part of an attempt stamp that names the state behind a value.

    The ledger's index members are read by name, not by position, so a member
    added to or reordered within the ledger stamp can no longer shift which
    member this compares. The index file's own identity is not among the
    members ``ledger.index_state_stamp`` returns, because a read rewrites that
    file: its identity moves across every refresh without the source changing,
    and comparing it would make the second caller of one read a miss. ``None``
    stands for a stamp that could not be taken, which matches nothing.
    """
    if stamp is None:
        return None
    index = stamp[0]
    if not isinstance(index, Mapping):
        return None
    members = tuple((name, index[name]) for name in sorted(index))
    return (members, stamp[1], tuple(stamp[2]), stamp[3])


def _cached_attempts(
    key: tuple[Any, ...],
    project: str,
    root: str | Path | None,
    pointers: list[dict[str, Any]] | None,
    compute: Callable[[], Any],
) -> Any:
    """Serialize cache misses so concurrent reads aggregate a snapshot once.

    A memo is published only under the stamp taken before the ledger read,
    because that stamp names the state the value is a reading of. The stamp
    taken after the read names the state the read happened to end in, which may
    include a live pointer written while the aggregate ran, and a value
    computed before that write is not a reading of it. Publishing under that
    stamp would answer every later reader whose stamp shows the late pointer
    with the older value, so the pointer would be missing from the result for
    as long as its stamp stands. A caller is therefore served only when its
    stamp matches the one its value was computed from, and a read that raced
    recomputes once, on its own stamp, where the pointer is present.

    The index file's own identity is left out of that comparison. A read
    rewrites that file, so its identity moves across every refresh without the
    ledger behind it changing, and no caller of the same read needs it to hold
    still. The ledger's own identity and version, and the volatile members — the
    newest run file and the live-pointer set — are compared, so a caller whose
    state moved recomputes rather than being served an older value.
    """
    with _ATTEMPT_CACHE_LOCK:
        before = _attempt_inputs(project, root, pointers)
        cached = _ATTEMPT_CACHE.get(key)
        state = _attempt_state(before)
        if (
            state is not None
            and cached is not None
            and state == _attempt_state(cached[0])
        ):
            return copy.deepcopy(cached[1])
        value = compute()
        after = _attempt_state(_attempt_inputs(project, root, pointers))
        if state is not None and state == after:
            _ATTEMPT_CACHE[key] = (before, copy.deepcopy(value))
            if len(_ATTEMPT_CACHE) > _ATTEMPT_CACHE_LIMIT:
                _ATTEMPT_CACHE.pop(next(iter(_ATTEMPT_CACHE)))
        return value


def section_attempts_by_plan(
    project: str,
    root: str | Path | None = None,
    pointers: list[dict[str, Any]] | None = None,
    *,
    only_plan: str | None = None,
    only_section: str | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Derive section attempts from distinct executable run ids.

    Committed rows settle an outcome; a live pointer for the same run id adds
    nothing. The legacy ``data-attempts`` attribute is not an input.
    """

    def aggregate() -> dict[str, dict[str, dict[str, Any]]]:
        from reckon.crew import runs

        history_rows = ledger.picker_runs(project, root)
        live = (
            pointers
            if pointers is not None
            else runs._list_live_records(project=project)
        )
        return _group_section_attempts(
            project,
            history_rows,
            live,
            only_plan=only_plan,
            only_section=only_section,
        )

    return _cached_attempts(
        ("group", project, str(root), only_plan, only_section),
        project,
        root,
        pointers,
        aggregate,
    )


def _group_section_attempts(
    project: str,
    history_rows: Iterable[Mapping[str, Any]],
    pointers: list[dict[str, Any]],
    *,
    only_plan: str | None = None,
    only_section: str | None = None,
    settled_run_ids: set[str] | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Apply one run-id and outcome rule to full or selected history rows."""
    from reckon._plan_html import section_record_id

    wanted_section = section_record_id(only_section) if only_section else None
    observed: dict[str, tuple[str, str, dict[str, Any]]] = {}
    settled_ids = set(settled_run_ids or ())
    for row in history_rows:
        if (
            not isinstance(row, Mapping)
            or row.get("role") not in EXECUTABLE_SECTION_ROLES
        ):
            continue
        run_id = str(row.get("run_id") or "")
        plan = str(row.get("plan") or "")
        section = section_record_id(row.get("section"))
        if run_id:
            settled_ids.add(run_id)
        if (only_plan is not None and plan != only_plan) or (
            wanted_section is not None and section != wanted_section
        ):
            continue
        if not run_id or not plan or not section:
            continue
        gate = str(row.get("gate") or "")
        status = (
            "promoted"
            if gate == "passed"
            else "failed"
            if gate == "failed"
            else "superseded"
        )
        observed[run_id] = (
            plan,
            section,
            {
                "run_id": run_id,
                "status": status,
                **(
                    {"failure_classification": row.get("failure_classification")}
                    if status == "failed"
                    else {}
                ),
            },
        )
    for pointer in pointers:
        if (
            not isinstance(pointer, Mapping)
            or pointer.get("project") != project
            or pointer.get("role") not in EXECUTABLE_SECTION_ROLES
        ):
            continue
        run_id = str(pointer.get("run_id") or "")
        node = pointer.get("node") or {}
        plan = str(node.get("plan") or "") if isinstance(node, Mapping) else ""
        section = (
            section_record_id(node.get("section")) if isinstance(node, Mapping) else ""
        )
        if (
            run_id
            and (
                (only_plan is None and wanted_section is None)
                or run_id not in settled_ids
            )
            and run_id not in observed
            and plan
            and section
            and (only_plan is None or plan == only_plan)
            and (wanted_section is None or section == wanted_section)
        ):
            observed[run_id] = (
                plan,
                section,
                {"run_id": run_id, "status": "in_flight"},
            )
    grouped: dict[str, dict[str, dict[str, Any]]] = {}
    for plan, section, outcome in (observed[key] for key in sorted(observed)):
        record = grouped.setdefault(plan, {}).setdefault(
            section, {"attempts": 0, "attempt_outcomes": []}
        )
        record["attempts"] += 1
        record["attempt_outcomes"].append(outcome)
    return grouped


def section_attempt_count(
    project: str,
    plan: str,
    section: str,
    root: str | Path | None = None,
) -> int:
    """Count one section from indexed run payloads and raw live pointers.

    Refreshing headers checks the ledger sources and yields all settled run ids.
    The indexed query decodes only rows for this plan; section spelling is then
    normalized in Python, as it is for full plan views.
    """
    from reckon._plan_html import section_record_id

    wanted = section_record_id(section)
    if not project or not plan or not wanted:
        return 0
    return _cached_attempts(
        ("count", project, str(root), plan, wanted),
        project,
        root,
        None,
        lambda: _section_attempt_count_uncached(project, plan, section, wanted, root),
    )


def _section_attempt_count_uncached(
    project: str, plan: str, section: str, wanted: str, root: str | Path | None
) -> int:
    from reckon import run_store
    from reckon.crew import runs

    stored = run_store.stored_run_rows(project, plan=plan)
    if stored is not None:
        # The store selects the plan's rows itself, so the count decodes those
        # rows and the run identities, never the whole history.
        identities = run_store.stored_run_rows(project, fields=("run_id",)) or []
        grouped = _group_section_attempts(
            project,
            [row for row in stored if row.get("role") in EXECUTABLE_SECTION_ROLES],
            runs._list_live_records(project=project),
            only_plan=plan,
            only_section=section,
            settled_run_ids={str(row["run_id"]) for row in identities},
        )
        return grouped.get(plan, {}).get(wanted, {}).get("attempts", 0)
    headers, _version = ledger.indexed_headers(project, root)
    header_rows = headers.get("runs", [])
    settled = {
        str(row.get("run_id"))
        for row in header_rows
        if isinstance(row, Mapping) and row.get("run_id")
    }
    roles = tuple(sorted(EXECUTABLE_SECTION_ROLES))
    role_slots = ", ".join("?" for _ in roles)
    query = (
        "SELECT payload FROM aggregate_rows "  # noqa: S608 - role values are bound
        "WHERE json_extract(payload, '$.plan') = ? "
        f"AND json_extract(payload, '$.role') IN ({role_slots}) "
        "UNION ALL SELECT payload FROM records "
        "WHERE name NOT IN (SELECT run_id FROM aggregate_rows WHERE run_id IS NOT NULL) "
        "AND json_extract(payload, '$.plan') = ? "
        f"AND json_extract(payload, '$.role') IN ({role_slots})"
    )
    if any(isinstance(row, Mapping) and set(row) - {"run_id"} for row in header_rows):
        # An unreadable index makes indexed_headers return authoritative full rows.
        rows = [
            row
            for row in header_rows
            if isinstance(row, Mapping)
            and row.get("plan") == plan
            and row.get("role") in EXECUTABLE_SECTION_ROLES
        ]
    else:
        try:
            index_uri = ledger._run_index_path(project, root).as_uri() + "?mode=ro"
            with closing(sqlite3.connect(index_uri, uri=True)) as connection:
                rows = [
                    json.loads(payload)
                    for (payload,) in connection.execute(
                        query, (plan, *roles, plan, *roles)
                    )
                ]
        except (OSError, sqlite3.Error):
            return (
                section_attempts_by_plan(
                    project, root, only_plan=plan, only_section=section
                )
                .get(plan, {})
                .get(wanted, {})
                .get("attempts", 0)
            )
    grouped = _group_section_attempts(
        project,
        rows,
        runs._list_live_records(project=project),
        only_plan=plan,
        only_section=section,
        settled_run_ids=settled,
    )
    return grouped.get(plan, {}).get(wanted, {}).get("attempts", 0)


def with_section_attempts(
    project: str,
    slug: str,
    sections: list[dict[str, Any]],
    root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Add run-derived attempts to section records for a delivered plan view."""
    from reckon._plan_html import section_record_id

    by_section = section_attempts_by_plan(project, root).get(slug, {})
    enriched = []
    for record in sections:
        details = by_section.get(section_record_id(record["id"]))
        item = {**record, "attempts": details["attempts"] if details else 0}
        if details:
            item["attempt_outcomes"] = details["attempt_outcomes"]
        enriched.append(item)
    return enriched


def partition_live_runs(
    project: str,
    pointers: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """Split one project's live runs into those in flight and those interrupted.

    The two want opposite actions, so they are never folded into one count. A
    run still in flight is waited on; an interrupted run needs a decision —
    resume where a session survived, redispatch otherwise. Interruption is
    judged by the shared classifier, so the roadmap, the sprint view and
    ``recover`` cannot disagree about which runs stopped involuntarily. Every
    other reading stays in flight, so a run whose liveness cannot be proven is
    still counted as running rather than mistaken for a death.
    """

    from reckon import crew
    from reckon.crew.node import INTERRUPTED_RUN_PHASE
    from reckon.crew.recovery import classify_pointer

    if pointers is None:
        try:
            pointers = crew.list_live()
        except OSError:
            pointers = []

    project_pointers = [
        pointer
        for pointer in pointers
        if isinstance(pointer, dict) and pointer.get("project") == project
    ]
    in_flight: dict[str, list[dict[str, Any]]] = {}
    interrupted: dict[str, list[dict[str, Any]]] = {}
    recorded = _recorded_live_run_classifications(project)
    classifier = classify_pointer
    if accepts_keyword(classify_pointer, "pointers"):
        classifier = partial(classify_pointer, pointers=project_pointers)
    for pointer in project_pointers:
        plan = _run_target_plan(pointer)
        if not plan:
            continue
        classified = run_classification_record(
            pointer, classify=classifier, recorded=recorded
        )
        classification = run_classification(classified)
        row = _run_row(
            pointer,
            classification=classification,
            process_alive=classified.get("process_alive"),
        )
        if classification == INTERRUPTED_RUN_PHASE:
            row["reason"] = str(classified.get("detail") or "")
            row["next_action"] = str(classified.get("next_action") or "")
            interrupted.setdefault(plan, []).append(row)
        else:
            if classification == BLOCKED_RUN_CLASSIFICATION:
                # A blocked run is in flight in the sense that it holds its
                # section and its write paths, so it is not counted as a death;
                # it is the reason it stopped that a section row has to be able
                # to name, and that reason is the record's own text.
                row["reason"] = str(classified.get("detail") or "")
            in_flight.setdefault(plan, []).append(row)
    for grouped in (in_flight, interrupted):
        for runs in grouped.values():
            runs.sort(key=lambda run: run["run_id"])
    return in_flight, interrupted


def in_flight_by_plan(
    project: str,
    pointers: list[dict[str, Any]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Group the runs still in flight for one project by their target plan.

    This is the in-flight half of :func:`partition_live_runs`; the interrupted
    half is the same call's second return, so a reader wanting both calls the
    partition once rather than walking and classifying every run twice.
    """

    in_flight, _interrupted = partition_live_runs(project, pointers)
    return in_flight


class ViewRequestError(ValueError):
    """A stable, agent-readable request error."""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


@dataclass(frozen=True)
class ResourceSelector:
    """Stable typed identity used by every progressive response."""

    project: str
    type: str
    id: str
    archived: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "type": self.type,
            "id": self.id,
            "archived": self.archived,
        }


def compact_size(value: Any) -> int:
    """Return deterministic compact UTF-8 JSON size."""

    return len(
        json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    )


def storage_schema_for(resource_type: str) -> dict[str, Any]:
    """Return the storage contract for one canonical resource type."""

    from reckon._schema import Blocker, Milestone, Sprint, TimelineEntry

    if resource_type in {"plan", "research", "evidence"}:
        from reckon._schema import gen_json_schema

        return gen_json_schema()

    if resource_type in {"sprint", "milestone", "blocker"}:
        model = {
            "sprint": Sprint,
            "milestone": Milestone,
            "blocker": Blocker,
        }[resource_type]
        schema = model.model_json_schema()
        schema["title"] = f"reckon {resource_type.title()}Resource"
        schema["schemaVersion"] = RESPONSE_SCHEMA_VERSION
        properties = schema.setdefault("properties", {})
        properties["type"] = {"const": resource_type, "type": "string"}
        properties["version"] = {"minimum": 0, "type": "integer"}
        schema["required"] = sorted(
            set(schema.get("required") or []) | {"id", "type", "version"}
        )
        return schema

    if resource_type == "timeline":
        return {
            "title": "reckon TimelineResource",
            "schemaVersion": RESPONSE_SCHEMA_VERSION,
            "type": "object",
            "additionalProperties": False,
            "required": ["id", "type", "version", "events"],
            "properties": {
                "id": {"const": "timeline", "type": "string"},
                "type": {"const": "timeline", "type": "string"},
                "version": {"minimum": 0, "type": "integer"},
                "events": {
                    "type": "array",
                    "items": TimelineEntry.model_json_schema(),
                },
            },
        }

    if resource_type == "project":
        return {
            "title": "reckon ProjectResource",
            "schemaVersion": RESPONSE_SCHEMA_VERSION,
            "type": "object",
            "additionalProperties": True,
            "required": ["project", "type", "version"],
            "properties": {
                "project": {"type": "string"},
                "type": {"const": "project", "type": "string"},
                "version": {"minimum": 0, "type": "integer"},
                "owner": {"type": "string"},
                "published": {"type": "string"},
                "scope": {
                    "type": "object",
                    "properties": {
                        "owns": {"type": "array", "items": {"type": "string"}},
                        "excludes": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "routes": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "required": ["work", "project"],
                                "properties": {
                                    "work": {"type": "string"},
                                    "project": {"type": "string"},
                                },
                            },
                        },
                    },
                },
            },
        }
    if resource_type == "review":
        return {
            "title": "reckon ReviewResource",
            "schemaVersion": RESPONSE_SCHEMA_VERSION,
            "type": "object",
            "additionalProperties": True,
            "required": [
                "id",
                "type",
                "version",
                "reviewed_at",
                "reviewed_by",
                "basis",
                "findings",
                "priority",
            ],
        }

    raise ViewRequestError(
        "invalid_resource",
        f"No storage schema exists for resource type {resource_type!r}.",
    )


def normalize_view(
    view: str | None, *, accepted: Iterable[str] = TYPED_VIEW_NAMES
) -> str:
    """Validate a view name, defaulting typed calls to ``summary``.

    ``accepted`` is the set the calling surface composes. It defaults to the
    typed views, so a typed function refuses a name it does not serve rather
    than falling through to the shape it would otherwise return; a caller that
    serves more names passes its own set.
    """

    selected = (view or "summary").strip().lower()
    if selected not in accepted:
        choices = ", ".join(sorted(accepted))
        displayed = repr(view)
        if len(displayed) > 96:
            displayed = displayed[:93] + "..."
        raise ViewRequestError(
            "invalid_view",
            f"Unknown MCP response view {displayed}.",
            f"Choose one of: {choices}.",
        )
    return selected


def authored_plan_text(html_text: str) -> str:
    """Return the searchable prose one plan carries, read through the one reader.

    The search text keeps landed cards and marked landed notes: the reader is
    asked for both, so a ``div[data-reckon]`` note and a landed card's interior
    are retained, unlike the review digests, which subtract every marked
    element. Its sections are joined in document order with the prose between
    them, so the shape matches the retired walk without a second HTML reader.
    """

    return " ".join(
        prose
        for _identity, prose in section_prose(
            html_text or "", keep_landed_cards=True, keep_landed_notes=True
        )
    )


def _authored_section_headings(html_text: str) -> list:
    """Locate each authored section's heading record from the shared spans."""
    return authored_section_headings(html_text)


def _record_text_response(
    selector: ResourceSelector,
    version: int,
    data: dict[str, Any],
    *,
    section: str | None,
    html_text: str | None,
) -> dict[str, Any]:
    """Serve a cumulative evidence record's whole text through the text view.

    A record's fragments are appended after the document rather than into one
    of its sections, so a section read cannot carry the anchors they hold. The
    record is therefore served whole — the composed bytes, or the record's own
    bytes when composition failed — in the ``html``/``text`` fields the text
    view already uses for a plan's authored section.
    """

    if isinstance(section, str) and section.strip():
        raise ViewRequestError(
            "section_not_applicable",
            "An evidence record is served whole, not one section at a time.",
            "Drop the section argument to read the record.",
        )
    text = html_text or ""
    return {
        "resource": selector.as_dict(),
        "version": version,
        "view": "section",
        "section": {
            "id": selector.id,
            "heading": data.get("title") or selector.id,
            "text": " ".join(BeautifulSoup(text, "html.parser").stripped_strings),
            "html": text,
            "declaration": None,
            "record": None,
            "comments": [],
        },
    }


def _authored_heading_html(heading: Tag) -> str:
    """Render a heading without opt-in typed-record attributes."""

    rendered = BeautifulSoup(str(heading), "html.parser").find(True)
    if rendered is None:
        return str(heading)
    if machinery_kind(rendered.attrs) == "section":
        for attribute in tuple(rendered.attrs):
            if (
                attribute == RECKON_ATTRIBUTE
                or attribute
                in {
                    "data-effort-hours",
                    "data-attempts",
                    "data-status",
                    "data-links",
                }
                or attribute.startswith("data-capability-")
            ):
                del rendered.attrs[attribute]
    return str(rendered)


def _section_response(
    selector: ResourceSelector,
    version: int,
    data: dict[str, Any],
    *,
    section: str | None,
    html_text: str | None,
) -> dict[str, Any]:
    """Select one authored section and attach its typed plan context."""

    if selector.type != "plan":
        raise ViewRequestError(
            "invalid_section_view",
            "The section view is available only for plan resources.",
            "Select a plan resource or choose another response view.",
        )
    if not isinstance(section, str) or not section.strip():
        raise ViewRequestError(
            "section_required",
            "view='section' requires a non-empty section identity.",
            "Pass the id of an authored section heading or its wrapping "
            "section element.",
        )
    identity = section.strip()
    if (
        len(identity) > MAX_SELECTOR_LENGTH
        or identity in {".", ".."}
        or not _SAFE_SEGMENT.fullmatch(identity)
    ):
        raise ViewRequestError(
            "invalid_section",
            "section must be one safe heading identity.",
        )
    identity = section_record_id(identity)
    authored = _authored_section_headings(html_text or "")
    selected = next(
        (heading for section_id, heading in authored if section_id == identity),
        None,
    )
    available = [section_id for section_id, _heading in authored]
    if selected is None:
        available_text = ", ".join(available) or "none"
        raise ViewRequestError(
            "section_not_found",
            (
                f"Section {identity!r} was not found in plan {selector.id!r}; "
                f"available sections: {available_text}."
            ),
            "Choose one of the available section identities.",
        )

    source = html_text or ""
    opening, closing = selected.heading_span
    rendered_heading = BeautifulSoup(source[opening:closing], "html.parser").find(True)
    fragments = [_authored_heading_html(rendered_heading)]
    body_source = source[slice(*selected.body_span)]
    body = BeautifulSoup(body_source, "html.parser")
    for element in body.select(f"section[{RECKON_ATTRIBUTE}]"):
        if machinery_kind(element.attrs) is not None:
            element.decompose()
    fragments.extend(
        str(element).strip() for element in body.contents if str(element).strip()
    )
    section_html = "\n".join(fragments)
    section_text = " ".join(
        prose
        for section_id, prose in section_prose(
            source, keep_landed_cards=True, keep_landed_notes=True
        )
        if section_id == identity
    )
    record = next(
        (
            item
            for item in data.get("sections") or []
            if isinstance(item, dict) and item.get("id") == identity
        ),
        None,
    )
    return {
        "resource": selector.as_dict(),
        "version": version,
        "view": "section",
        "section": {
            "id": identity,
            "heading": selected.text,
            "text": section_text,
            "html": section_html,
            "declaration": (data.get("section_declarations") or {}).get(identity),
            "record": record,
            "comments": list((data.get("comments") or {}).get(identity) or []),
        },
    }


def normalize_selector(
    resource: dict[str, Any],
    *,
    fallback_project: str | None = None,
) -> ResourceSelector:
    """Validate the public ``resource`` selector."""

    if not isinstance(resource, dict):
        raise ViewRequestError(
            "invalid_resource",
            "resource must be an object with project, type, and id fields.",
        )
    project = resource.get("project") or fallback_project
    resource_type = str(resource.get("type") or "").strip().lower()
    if resource_type == "doc":
        resource_type = "research"
    resource_id = resource.get("id")
    archived = resource.get("archived", False)
    if not isinstance(project, str) or not project.strip():
        raise ViewRequestError("invalid_resource", "resource.project is required.")
    if resource_type not in RESOURCE_TYPES - {"audit"}:
        raise ViewRequestError(
            "invalid_resource",
            f"Unsupported resource type {resource_type!r}.",
            "Use plan, research, evidence, sprint, milestone, blocker, timeline, or project.",
        )
    if not isinstance(resource_id, str) or not resource_id.strip():
        raise ViewRequestError("invalid_resource", "resource.id is required.")
    for label, value in (("project", project.strip()), ("id", resource_id.strip())):
        if (
            len(value) > MAX_SELECTOR_LENGTH
            or value in {".", ".."}
            or not _SAFE_SEGMENT.fullmatch(value)
        ):
            raise ViewRequestError(
                "invalid_resource",
                f"resource.{label} must be one safe path segment.",
            )
    if not isinstance(archived, bool):
        raise ViewRequestError(
            "invalid_resource", "resource.archived must be true or false."
        )
    return ResourceSelector(
        project=project.strip(),
        type=resource_type,
        id=resource_id.strip(),
        archived=archived,
    )


def error_response(
    error: str,
    message: str,
    *,
    selector: ResourceSelector | None = None,
    operation: str = "read",
    hint: str = "",
    **extra: Any,
) -> dict[str, Any]:
    """Build the bounded structured error contract."""

    def bounded(value: Any, depth: int = 0) -> Any:
        if isinstance(value, str):
            if len(value) <= MAX_ERROR_TEXT_LENGTH:
                return value
            return value[: MAX_ERROR_TEXT_LENGTH - 3] + "..."
        if depth >= 4:
            return "<omitted>"
        if isinstance(value, dict):
            return {
                str(key)[:MAX_ERROR_TEXT_LENGTH]: bounded(item, depth + 1)
                for key, item in list(value.items())[:MAX_ERROR_COLLECTION_ITEMS]
            }
        if isinstance(value, (list, tuple)):
            return [
                bounded(item, depth + 1) for item in value[:MAX_ERROR_COLLECTION_ITEMS]
            ]
        return value

    result: dict[str, Any] = {
        "ok": False,
        "error": error,
        "message": message,
        "operation": operation,
    }
    if selector is not None:
        result["resource"] = selector.as_dict()
    result.update(extra)
    if hint:
        result["hint"] = hint
    return bounded(result)


def _cursor(offset: int) -> str:
    raw = json.dumps({"offset": offset}, separators=(",", ":"), sort_keys=True)
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _cursor_offset(cursor: str | None) -> int:
    if not cursor:
        return 0
    if not isinstance(cursor, str) or len(cursor) > MAX_CURSOR_LENGTH:
        raise ViewRequestError(
            "invalid_cursor",
            "The pagination cursor is invalid.",
            "Restart from the first page by omitting cursor.",
        )
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        value = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        offset = value["offset"]
        if (
            not isinstance(offset, int)
            or isinstance(offset, bool)
            or offset < 0
            or set(value) != {"offset"}
        ):
            raise ValueError
        return offset
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ViewRequestError(
            "invalid_cursor",
            "The pagination cursor is invalid.",
            "Restart from the first page by omitting cursor.",
        ) from exc


def paginate(
    records: list[Any],
    *,
    cursor: str | None,
    limit: int | None,
) -> tuple[list[Any], dict[str, Any]]:
    """Return one deterministic cursor page."""

    if limit is None:
        page_size = DEFAULT_PAGE_SIZE
    elif not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ViewRequestError("invalid_limit", "limit must be a positive integer.")
    else:
        page_size = min(limit, MAX_PAGE_SIZE)
    offset = _cursor_offset(cursor)
    if offset > len(records):
        raise ViewRequestError(
            "invalid_cursor",
            "The pagination cursor points beyond the available records.",
            "Restart from the first page by omitting cursor.",
        )
    page = records[offset : offset + page_size]
    next_offset = offset + len(page)
    return page, {
        "count": len(page),
        "total": len(records),
        "next_cursor": _cursor(next_offset) if next_offset < len(records) else None,
    }


def _paged_plan_state(
    data: dict[str, Any],
    *,
    cursor: str | None,
    limit: int | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Reduce a plan's section records to one page, keeping every other fact.

    A large plan's whole section list is the part of its state that grows without
    bound, so it is the part paged: the page carries its own total and cursor, so
    a reader that needs the rest asks for the next page rather than reading the
    file. A plan with no section records is returned unchanged.
    """

    sections = [
        item for item in data.get("sections") or [] if isinstance(item, Mapping)
    ]
    if not sections:
        return dict(data), None
    page, pagination = paginate(sections, cursor=cursor, limit=limit)
    return {**data, "sections": page}, pagination


def _paged_findings(
    payload: Mapping[str, Any],
    view: str,
    *,
    cursor: str | None,
    limit: int | None,
) -> dict[str, Any]:
    """Page a project's finding groups, carrying each page's rows with it.

    The flat ``rows`` list duplicates every row the groups already hold, so it is
    rebuilt from the page rather than shipped whole beside them, and the group
    count and cursor travel with it. Recurrence is read from the records, not
    from a page, so a group's count is the same whichever page it lands on.
    """

    groups = [item for item in payload.get("paths") or [] if isinstance(item, Mapping)]
    if not groups:
        return {"ok": True, "view": view, **payload}
    page, pagination = paginate(groups, cursor=cursor, limit=limit)
    rows = [row for group in page for row in (group.get("rows") or [])]
    return {
        **payload,
        "ok": True,
        "view": view,
        "paths": page,
        "rows": rows,
        "pagination": pagination,
    }


def _open_decisions(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Decisions a reader can act on, with the status that holds each one.

    A decision that records a choice is settled and is left out. What remains is
    published by key, question and options, and — when the roadmap holds it
    rather than leaving it plainly open — the status that holds it, so a gated
    or deferred decision does not read like an open one. A plainly open decision
    states no status, which is what makes the field worth reading: its presence
    is the news. A plan-level gated decision raises no blocker, so the blocker
    list is not where a reader can see it.
    """

    from reckon.roadmap import _decision_rows

    held = {
        str(row.get("id") or ""): str(row.get("status") or "")
        for row in _decision_rows(data)
        if row.get("status") in {"gated", "deferred"}
    }
    decisions: list[dict[str, Any]] = []
    for key, value in (data.get("decisions") or {}).items():
        if not isinstance(value, dict) or value.get("choice"):
            continue
        entry = {
            "key": key,
            "question": value.get("title", ""),
            "options": list(value.get("choices") or []),
        }
        if held.get(key):
            entry["status"] = held[key]
        decisions.append(entry)
    return decisions


def _followup_record(item: dict[str, Any], *, include_prompts: bool) -> dict[str, Any]:
    result = {
        "id": item.get("id", ""),
        "title": item.get("title", ""),
        "body": item.get("body", ""),
        "recommends_skill": item.get("recommends_skill", ""),
        "capability": item.get("capability") or {},
    }
    if include_prompts:
        result["prompt"] = item.get("prompt", "")
    return result


def _next_action(
    data: dict[str, Any], *, include_prompts: bool
) -> dict[str, Any] | None:
    for item in data.get("followups") or []:
        if isinstance(item, dict) and item.get("status", "open") == "open":
            return _followup_record(item, include_prompts=include_prompts)
    return None


def _relations(data: dict[str, Any]) -> dict[str, list[Any]]:
    relations: dict[str, list[Any]] = {}
    for field in (
        "depends_on",
        "blocks",
        "informs",
        "evidence_for",
        "verifies",
        "supersedes",
    ):
        value = data.get(field)
        if value:
            relations[field] = list(value) if isinstance(value, list) else [value]
    return relations


def _blocking(data: dict[str, Any], deps: list[dict[str, Any]]) -> list[Any]:
    from reckon.roadmap import split_unpassed_gates

    explicit = data.get("blocked_by")
    result = list(explicit) if isinstance(explicit, list) else []
    result.extend(unresolved_dependencies(deps))
    # Transition gates hold a closure or a choice, not execution, so the
    # roadmap's execution split governs what counts as blocking here too. A gate
    # naming only later sections holds those sections, not the plan, so it never
    # reaches this list; the summary reports it beside it.
    plan_holding, _section_holding = split_unpassed_gates(data)
    result.extend(plan_holding)
    return result


def _assembled_blocking(state: Mapping[str, Any]) -> list[Any]:
    """Publish an assembled blocker list in the summary's established shape.

    A reader of the summary already knows two row shapes: an explicit blocker is
    its bare id, and a resolved dependency is a ``ref``/``found``/``status`` row.
    Those stay as they were, so a summary pinned on them does not change, and
    every other hold the assembly reports — a held path, an unpassed gate, the
    placeholder standing for a stored blocked status — keeps its row and is told
    apart by its ``kind``.

    An open decision is the exception: the summary publishes its question and
    options under ``open_decisions`` (and, when a transition edge or a recorded
    rationale holds it, the status that holds it), so listing the same fields
    again here would only grow the payload. The blocker list carries a reference
    to the decision instead, and the roadmap keeps publishing the full row. The
    reference names no plan because every plan-level hold in this list belongs
    to the plan the summary is about, which the ``resource`` block already
    names — the same reason an explicit blocker is published as a bare id.
    """

    decision_reference = ("kind", "id")

    published: list[Any] = []
    for row in state.get("blocking") or []:
        if not isinstance(row, Mapping):
            published.append(row)
        elif row.get("kind") == "decision":
            published.append(
                {
                    key: row[key]
                    for key in decision_reference
                    if row.get(key) is not None
                }
            )
        elif row.get("kind") == "explicit":
            if row.get("id"):
                published.append(row.get("id"))
        else:
            published.append(dict(row))
    return published


def _section_gate_blockers(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Report the gates that hold only the sections they name."""

    from reckon.roadmap import split_unpassed_gates

    _plan_holding, section_holding = split_unpassed_gates(data)
    return section_holding


def _section_target_plan(
    dep: dict[str, Any], checkout: str | None
) -> dict[str, Any] | None:
    """Read the plan a section-scoped row points at, through the row's own scope."""

    project = str(dep.get("project") or "")
    slug = str(dep.get("slug") or "")
    if not project or not slug:
        return None
    from reckon._store import read_plan

    try:
        data, _version = read_plan(
            project, slug, None if dep.get("scope") == "external" else checkout
        )
    except Exception:  # noqa: BLE001 — resolution must degrade, not raise
        return None
    return data or None


def _section_target_satisfied(dep: dict[str, Any], checkout: str | None = None) -> bool:
    """Whether a section-scoped row's target is satisfied, from its owner.

    Readiness is the roadmap's answer, never the status a section-scoped row
    also carries: that status names the target plan or the section's own
    declaration, and neither is the readiness of the section the row names. An
    undeclared section of a terminal plan is unsatisfied as an edge target
    while its plan's status reads completed, so the two readings disagree on a
    real fixture and only the roadmap's is published here.

    A row resolved by the roadmap carries that verdict in ``satisfied``. Every
    other row is resolved the way the roadmap resolves its own: the target's
    declared section identities and :func:`reckon.roadmap._section_satisfied`
    over the target plan's own state. A target that cannot be read holds its
    waiting section, because an unobserved target is no evidence that it
    landed.
    """

    verdict = dep.get("satisfied")
    if verdict is not None:
        return bool(verdict)
    stage = str(dep.get("stage") or "")
    if not dep.get("found") or not stage:
        return False
    target = _section_target_plan(dep, checkout)
    if target is None:
        return False
    from reckon._schema import declared_section_identities
    from reckon.roadmap import _section_satisfied

    declarations = target.get("section_declarations")
    found_section = stage in declared_section_identities(target, declarations)
    return found_section and _section_satisfied(target, stage, declarations)


def _section_blocking(
    deps: list[dict[str, Any]], *, checkout: str | None = None
) -> list[dict[str, Any]]:
    """Report the sections that wait, each beside the targets it waits for.

    A section-scoped row holds one section of the owning plan, so it is
    reported here instead of in the plan-level blocking list, and only while
    its target is unresolved — the same test the plan-level list applies.

    The row states the target section's own condition, not its plan's, and the
    verdict is the roadmap's rather than a second derivation from the row's
    status: a wait whose target section reads satisfied holds nothing, whether
    the section was declared done or its gate passed.
    """

    waits: dict[str, list[dict[str, Any]]] = {}
    for dep in deps:
        if not is_section_scoped(dep):
            continue
        if _section_target_satisfied(dep, checkout):
            continue
        target = {
            "ref": dep.get("ref", ""),
            "found": bool(dep.get("found")),
            "status": dep.get("status", ""),
        }
        if dep.get("stage"):
            target["stage"] = dep["stage"]
        waits.setdefault(str(dep.get("source_section")), []).append(target)
    return [
        {"section": section, "ready": False, "waits_on": rows}
        for section, rows in sorted(waits.items())
    ]


def _plan_effort(data: dict[str, Any]) -> dict[str, Any] | None:
    """Return the plan estimate and its derived consumption in named units."""

    raw_hours = data.get("effort_hours")
    if raw_hours is None:
        return None
    estimated_hours = float(raw_hours)
    progress = float(data.get("impl", 0.0) or 0.0)
    spent_hours = estimated_hours * progress
    return {
        "estimated_hours": round(estimated_hours, 2),
        "spent_hours": round(spent_hours, 2),
        "remaining_hours": round(estimated_hours - spent_hours, 2),
        "unit": "worker-hours",
    }


def _sprint_capacity(data: dict[str, Any]) -> dict[str, Any]:
    """Return the summed plan estimates for a sprint in named units."""

    capacity = data.get("capacity")
    if isinstance(capacity, dict) and capacity.get("unit") == "worker-hours":
        return capacity
    total_hours = sum(
        float(item.get("effort_hours") or 0.0)
        for item in data.get("items") or []
        if isinstance(item, dict)
    )
    return {"total_hours": round(total_hours, 2), "unit": "worker-hours"}


def _state(
    selector: ResourceSelector,
    data: dict[str, Any],
    blocking: list[Any],
    *,
    stated_status: str | None = None,
) -> dict[str, Any]:
    resource_type = selector.type
    if resource_type == "plan":
        workflow_status = str(data.get("status") or "draft")
        age_days = modified_age_days(data.get("modified"))
        state = {
            "status": workflow_status,
            "effective_status": stated_status
            or effective_status(workflow_status, blocking),
            "progress": float(data.get("impl", 0.0) or 0.0),
            "age_days": age_days,
            "staleness": lifecycle_staleness(
                doc_type="plan",
                status=workflow_status,
                impl=data.get("impl"),
                age_days=age_days,
            ),
            "sprint": data.get("sprint") or None,
            "milestone": data.get("milestone") or None,
            "capability": data.get("capability") or {},
        }
        effort = _plan_effort(data)
        if effort is not None:
            state["effort"] = effort
        return state
    if resource_type == "research":
        reviewed_at = data.get("reviewed_at", "")
        return {
            "reviewed": bool(reviewed_at),
            "reviewed_at": reviewed_at,
            "source_quality": data.get("source_quality", ""),
        }
    if resource_type == "evidence":
        return {
            "verdict": data.get("verdict", ""),
            "recorded_at": data.get("recorded_at", ""),
            "environment": data.get("environment", ""),
        }
    if resource_type == "sprint":
        items = [item for item in data.get("items") or [] if isinstance(item, dict)]
        statuses = [
            str(item.get("effective_status") or item.get("status") or "pending")
            for item in items
        ]
        return {
            "status": data.get("status", "planned"),
            "starts": data.get("starts", ""),
            "ends": data.get("ends", ""),
            "items": len(items),
            "completed": sum(status in {"shipped", "done"} for status in statuses),
            "blocked": sum(status == "blocked" for status in statuses),
            "metrics": data.get("metrics") or sprint_metrics(items),
            "capacity": _sprint_capacity(data),
        }
    if resource_type == "milestone":
        return {
            "status": data.get("status", "planned"),
            "progress": float(data.get("pct", data.get("progress", 0)) or 0),
        }
    if resource_type == "blocker":
        return {
            "status": data.get("status", "open"),
            "owner": data.get("owner", ""),
            "next": data.get("next", ""),
        }
    if resource_type == "timeline":
        return {"events": len(data.get("events") or [])}
    if resource_type == "project":
        summary = data.get("summary") or {}
        return {
            "active_sprint_id": data.get("active_sprint_id"),
            "plans": summary.get("plans", 0),
            "artifacts": summary.get("artifacts", 0),
            "open_followups": summary.get("open_followups", 0),
            "open_questions": summary.get("open_questions", 0),
            "open_decisions": summary.get("open_decisions", 0),
        }
    if resource_type == "review":
        findings = list(data.get("findings") or [])
        priority = list(data.get("priority") or [])
        return {
            "reviewed_at": data.get("reviewed_at", ""),
            "reviewed_by": data.get("reviewed_by", ""),
            "findings": len(findings),
            "current_findings": sum(bool(row.get("current")) for row in findings),
            "priority_rows": len(priority),
            "sprint_order": list(data.get("sprint_order") or []),
        }
    return {}


def _summary(
    selector: ResourceSelector,
    version: int,
    data: dict[str, Any],
    *,
    deps: list[dict[str, Any]],
    include_prompts: bool,
    checkout: str | None = None,
) -> dict[str, Any]:
    if include_prompts:
        raise ViewRequestError(
            "invalid_view_option",
            "Summary responses never include full followup prompts.",
            "Use view='detail' with include_prompts=true.",
        )
    assembled = data.get(BLOCKER_STATE_KEY) if selector.type == "plan" else None
    if isinstance(assembled, Mapping):
        # The plan's holds come from the assembly every other surface reads, so
        # a plan held by a plan-level open decision cannot read open here while
        # the roadmap and the served view report it blocked. The assembly also
        # states the effective status it derived those holds into, and that
        # answer is the one published rather than a second derivation.
        blocking = _assembled_blocking(assembled)
        stated_status = assembled.get("effective_status")
    else:
        blocking = _blocking(data, deps)
        stated_status = None
    result = {
        "resource": selector.as_dict(),
        "version": version,
        "view": "summary",
        "title": data.get("title")
        or data.get("theme")
        or data.get("name")
        or selector.id,
        "summary": data.get("summary") or data.get("description") or "",
        "state": _state(selector, data, blocking, stated_status=stated_status),
        "blocking": blocking,
        "open_decisions": _open_decisions(data),
        "next": _next_action(data, include_prompts=False),
        "warnings": list(data.get("compatibility_warnings") or []),
    }
    if selector.type == "plan":
        result["section_blocking"] = _section_blocking(deps, checkout=checkout)
        result["section_gate_blockers"] = _section_gate_blockers(data)
        result["sections"] = list(data.get("sections") or [])
        result["todos"] = list(data.get("todos") or [])
    return result


def _detail(
    selector: ResourceSelector,
    version: int,
    data: dict[str, Any],
    *,
    deps: list[dict[str, Any]],
    include_prompts: bool,
    checkout: str | None = None,
) -> dict[str, Any]:
    result = _summary(
        selector,
        version,
        data,
        deps=deps,
        include_prompts=False,
        checkout=checkout,
    )
    result["view"] = "detail"
    result["metadata"] = {
        key: data[key]
        for key in (
            "owner",
            "modified",
            "roi",
            "source",
            "source_quality",
            "verdict",
            "environment",
        )
        if data.get(key) not in (None, "")
    }
    result["relations"] = _relations(data)
    result["followups"] = [
        _followup_record(item, include_prompts=include_prompts)
        for item in data.get("followups") or []
        if isinstance(item, dict) and item.get("status", "open") == "open"
    ]
    result["questions"] = [
        item
        for item in data.get("questions") or []
        if isinstance(item, dict) and item.get("status", "open") == "open"
    ]
    if selector.type == "sprint":
        result["items"] = [
            {
                key: item.get(key)
                for key in (
                    "slug",
                    "title",
                    "status",
                    "effective_status",
                    "impl",
                    "capability",
                )
                if item.get(key) is not None
            }
            | ({"effort": _plan_effort(item)} if _plan_effort(item) is not None else {})
            for item in data.get("items") or []
            if isinstance(item, dict)
        ]
    elif selector.type == "timeline":
        result["events"] = list(data.get("events") or [])
    elif selector.type == "review":
        result["findings"] = list(data.get("findings") or [])
        result["priority"] = list(data.get("priority") or [])
        result["sprint_order"] = list(data.get("sprint_order") or [])
    return result


def _history_records(
    selector: ResourceSelector, data: dict[str, Any], *, include_prompts: bool
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for key, item in (data.get("decisions") or {}).items():
        if isinstance(item, dict) and item.get("choice"):
            records.append({"kind": "decision", "key": key, **item})
    for item in data.get("followups") or []:
        if isinstance(item, dict) and item.get("status") == "resolved":
            record = {"kind": "followup", **item}
            if not include_prompts:
                record.pop("prompt", None)
            records.append(record)
    for item in data.get("questions") or []:
        if isinstance(item, dict) and item.get("status") == "resolved":
            records.append({"kind": "question", **item})
    if selector.type == "timeline":
        records.extend(
            {"kind": "timeline", **item}
            for item in data.get("events") or []
            if isinstance(item, dict)
        )
    return records


def _response_schema(
    selector: ResourceSelector,
    view: str,
    *,
    context: str = "resource",
) -> dict[str, Any]:
    pagination = {
        "type": "object",
        "required": ["count", "total", "next_cursor"],
        "properties": {
            "count": {"type": "integer"},
            "total": {"type": "integer"},
            "next_cursor": {"type": ["string", "null"]},
        },
    }
    common: dict[str, Any] = {
        "type": "object",
        "required": ["resource", "version", "view"],
        "properties": {
            "resource": {
                "type": "object",
                "required": ["project", "type", "id", "archived"],
            },
            "version": {"type": "integer"},
            "view": {"const": view},
        },
    }
    if context != "audit":
        common["required"].append("provenance")
        common["properties"]["provenance"] = {
            "type": "object",
            "additionalProperties": False,
            "required": ["checkout", "branch", "content_digest"],
            "properties": {
                "checkout": {"type": "string"},
                "branch": {"type": "string"},
                "content_digest": {
                    "type": "string",
                    "pattern": "^sha256:[0-9a-f]{64}$",
                },
            },
        }
    if selector.type == "plan" and view not in {"schema", "version"}:
        common["properties"]["in_flight"] = {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["run_id", "member", "section", "started_at"],
                "properties": {
                    "run_id": {"type": "string"},
                    "member": {"type": "string"},
                    "section": {"type": "string"},
                    "started_at": {"type": "string"},
                },
            },
        }
    if view in {"summary", "detail"}:
        common["required"] += [
            "title",
            "summary",
            "state",
            "blocking",
            "open_decisions",
            "next",
            "warnings",
        ]
        common["properties"].update(
            {
                "title": {"type": "string"},
                "summary": {"type": "string"},
                "state": {"type": "object"},
                "blocking": {"type": "array"},
                "open_decisions": {"type": "array"},
                "next": {"type": ["object", "null"]},
                "warnings": {"type": "array"},
            }
        )
        if context == "discovery":
            common["required"] += ["resources", "pagination"]
            common["properties"].update(
                {
                    "resources": {"type": "array"},
                    "pagination": pagination,
                }
            )
            if view == "detail":
                common["required"] += [
                    "source_format",
                    "resource_versions",
                    "milestones",
                    "followups",
                    "questions",
                ]
                common["properties"].update(
                    {
                        "source_format": {"type": ["string", "null"]},
                        "resource_versions": {"type": "object"},
                        "milestones": {"type": "array"},
                        "followups": {"type": "array"},
                        "questions": {"type": "array"},
                    }
                )
        elif context == "audit" and view == "detail":
            common["required"] += ["findings", "pagination", "violations"]
            common["properties"].update(
                {
                    "findings": {"type": "array"},
                    "pagination": pagination,
                    "violations": {"type": "array"},
                }
            )
        elif context == "resource" and view == "detail":
            common["required"] += [
                "metadata",
                "relations",
                "followups",
                "questions",
            ]
            common["properties"].update(
                {
                    "metadata": {"type": "object"},
                    "relations": {"type": "object"},
                    "followups": {"type": "array"},
                    "questions": {"type": "array"},
                    "items": {"type": "array"},
                    "events": {"type": "array"},
                }
            )
    elif view == "history":
        common["required"] += ["records", "pagination"]
        common["properties"].update(
            {
                "records": {"type": "array"},
                "pagination": pagination,
            }
        )
    elif view == "section":
        common["required"].append("section")
        common["properties"]["section"] = {
            "type": "object",
            "required": [
                "id",
                "heading",
                "text",
                "html",
                "declaration",
                "record",
                "comments",
            ],
            "properties": {
                "id": {"type": "string"},
                "heading": {"type": "string"},
                "text": {"type": "string"},
                "html": {"type": "string"},
                "declaration": {"type": ["string", "null"]},
                "record": {"type": ["object", "null"]},
                "comments": {"type": "array"},
            },
        }
    elif view == "version":
        pass
    elif view == "raw":
        common["required"].append("data")
        common["properties"]["data"] = {}
    elif view == "schema":
        common["required"] += [
            "schema_version",
            "response_schema",
            "response_schemas",
        ]
        common["properties"].update(
            {
                "schema_version": {"type": "integer"},
                "response_schema": {"type": "object"},
                "response_schemas": {"type": "object"},
                "storage_schema": {"type": "object"},
                "op_vocab": {"type": "object"},
                "dos_donts": {"type": "object"},
            }
        )
        if context != "audit":
            common["required"] += ["storage_schema", "op_vocab", "dos_donts"]
    return common


def _response_schemas(
    selector: ResourceSelector, *, context: str
) -> dict[str, dict[str, Any]]:
    views = ("summary", "detail", "version", "raw", "schema")
    if context != "audit":
        views = ("summary", "detail", "history", "version", "raw", "schema")
    return {view: _response_schema(selector, view, context=context) for view in views}


def resource_view(
    selector: ResourceSelector,
    version: int,
    data: dict[str, Any],
    *,
    view: str,
    provenance: dict[str, str],
    deps: list[dict[str, Any]] | None = None,
    cursor: str | None = None,
    limit: int | None = None,
    include_prompts: bool = False,
    section: str | None = None,
    html_text: str | None = None,
    storage_schema: dict[str, Any] | None = None,
    op_vocab: dict[str, Any] | None = None,
    dos_donts: dict[str, Any] | None = None,
    response_context: str = "resource",
) -> dict[str, Any]:
    """Transform one canonical resource into the requested response view."""

    selected = normalize_view(view)
    if (
        selector.type == "plan"
        and selected in {"summary", "detail", "section", "raw"}
        and data.get("sections")
    ):
        data = {
            **data,
            "sections": with_section_attempts(
                selector.project,
                selector.id,
                data["sections"],
                provenance.get("checkout"),
            ),
        }
    if selector.type == "review" and selected in {"summary", "detail"}:
        checkout = provenance.get("checkout")
        if checkout:
            discovered = index_discovery(
                Path(checkout) / "docs",
                selector.project,
                Path(checkout) / "docs/state",
            )
            data = compose_review(
                data,
                discovered.get("inventory", []),
                discovered.get("sprints", []),
                selector.project,
                discovered,
            )
    dependencies = deps or []
    result: dict[str, Any]
    if selected == "summary":
        result = _summary(
            selector,
            version,
            data,
            deps=dependencies,
            include_prompts=include_prompts,
            checkout=provenance.get("checkout"),
        )
    elif selected == "detail":
        result = _detail(
            selector,
            version,
            data,
            deps=dependencies,
            include_prompts=include_prompts,
            checkout=provenance.get("checkout"),
        )
    elif selected == "history":
        page, pagination = paginate(
            _history_records(selector, data, include_prompts=include_prompts),
            cursor=cursor,
            limit=limit,
        )
        result = {
            "resource": selector.as_dict(),
            "version": version,
            "view": "history",
            "records": page,
            "pagination": pagination,
        }
    elif selected == "section":
        if selector.type == "evidence":
            result = _record_text_response(
                selector,
                version,
                data,
                section=section,
                html_text=html_text,
            )
        else:
            result = _section_response(
                selector,
                version,
                data,
                section=section,
                html_text=html_text,
            )
    elif selected == "version":
        result = {
            "resource": selector.as_dict(),
            "version": version,
            "view": "version",
        }
    elif selected == "raw":
        reduced, pagination = _paged_plan_state(data, cursor=cursor, limit=limit)
        result = {
            "resource": selector.as_dict(),
            "version": version,
            "view": "raw",
            "data": reduced,
        }
        if pagination is not None:
            result["pagination"] = pagination
    else:
        return {
            "resource": selector.as_dict(),
            "version": version,
            "view": "schema",
            "provenance": provenance,
            "schema_version": RESPONSE_SCHEMA_VERSION,
            "response_schema": _response_schema(
                selector, selected, context=response_context
            ),
            "response_schemas": _response_schemas(selector, context=response_context),
            "storage_schema": storage_schema or {},
            "op_vocab": op_vocab or {},
            "dos_donts": dos_donts or {},
        }

    result["provenance"] = provenance
    if (
        selector.type == "plan"
        and not selector.archived
        and selected not in {"version", "schema"}
    ):
        runs = in_flight_by_plan(selector.project).get(selector.id)
        if runs:
            result["in_flight"] = runs
    return result


def discovery_view(
    project: str,
    raw: dict[str, Any],
    *,
    view: str,
    provenance: dict[str, str],
    cursor: str | None,
    limit: int | None,
    include_prompts: bool,
    storage_schema: dict[str, Any] | None = None,
    op_vocab: dict[str, Any] | None = None,
    dos_donts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build progressive project-discovery responses."""

    selected = normalize_view(view)
    selector = ResourceSelector(project=project, type="project", id=project)
    version = int((raw.get("resource_versions") or {}).get("project:project", 0))
    if selected == "raw":
        return {
            "resource": selector.as_dict(),
            "version": version,
            "view": "raw",
            "provenance": provenance,
            "data": raw,
        }
    if selected == "schema":
        return resource_view(
            selector,
            version,
            {},
            view="schema",
            provenance=provenance,
            storage_schema=storage_schema,
            op_vocab=op_vocab,
            dos_donts=dos_donts,
            response_context="discovery",
        )
    if selected == "history":
        page, pagination = paginate(
            list(raw.get("timeline") or []), cursor=cursor, limit=limit
        )
        return {
            "resource": selector.as_dict(),
            "version": version,
            "view": "history",
            "provenance": provenance,
            "records": [{"kind": "timeline", **item} for item in page],
            "pagination": pagination,
        }
    if include_prompts and selected == "summary":
        raise ViewRequestError(
            "invalid_view_option",
            "Summary responses never include full followup prompts.",
            "Use view='detail' with include_prompts=true.",
        )
    plan_resources = [
        {
            key: item.get(key)
            for key in (
                "slug",
                "type",
                "title",
                "status",
                "effective_status",
                "impl",
            )
            if item.get(key) not in (None, "")
        }
        | ({"effort": _plan_effort(item)} if _plan_effort(item) is not None else {})
        for item in raw.get("plans") or []
        if isinstance(item, dict)
    ]
    sprint_resources = [
        {
            "id": sprint.get("id"),
            "type": "sprint",
            "title": sprint.get("theme", ""),
            "status": sprint.get("status", ""),
            "items": len(sprint.get("items") or []),
            "completed": sum(
                (item.get("effective_status") or item.get("status"))
                in {"shipped", "done"}
                for item in sprint.get("items") or []
                if isinstance(item, dict)
            ),
            "blocked": sum(
                (item.get("effective_status") or item.get("status")) == "blocked"
                for item in sprint.get("items") or []
                if isinstance(item, dict)
            ),
            "capacity": _sprint_capacity(sprint),
        }
        for sprint in raw.get("sprints") or []
        if isinstance(sprint, dict)
    ]
    resources = sprint_resources + plan_resources
    page, pagination = paginate(resources, cursor=cursor, limit=limit)
    blockers = [
        {
            key: item.get(key)
            for key in ("id", "status", "summary", "owner", "next")
            if item.get(key) not in (None, "")
        }
        for item in raw.get("blockers") or []
        if isinstance(item, dict) and item.get("status", "open") != "resolved"
    ]
    followups = [
        item
        for item in raw.get("followups") or []
        if isinstance(item, dict) and item.get("status", "open") == "open"
    ]
    # The payload states an open-followup count only when it derived one: a
    # list-level read taken from the index has not opened the documents that
    # hold them, and zero would be a claim it cannot make.
    summary_source = raw.get("summary") or {}
    followup_clause = (
        f" {summary_source['open_followups']} open followups."
        if "open_followups" in summary_source
        else ""
    )
    result: dict[str, Any] = {
        "resource": selector.as_dict(),
        "version": version,
        "view": selected,
        "provenance": provenance,
        "title": project,
        "summary": f"{summary_source.get('plans', 0)} plans.{followup_clause}",
        "state": {
            "active_sprint_id": raw.get("active_sprint_id"),
            "source_format": raw.get("source_format", "legacy-index"),
            **(raw.get("summary") or {}),
        },
        "blocking": blockers,
        "open_decisions": [],
        "next": (
            _followup_record(followups[0], include_prompts=False) if followups else None
        ),
        "warnings": [],
        "resources": page,
        "pagination": pagination,
    }
    if isinstance(raw.get("review"), dict):
        result["review"] = raw["review"]
    if selected == "detail":
        result["source_format"] = raw.get("source_format")
        result["resource_versions"] = raw.get("resource_versions") or {}
        result["milestones"] = list(raw.get("milestones") or [])
        result["followups"] = [
            _followup_record(item, include_prompts=include_prompts)
            for item in followups
        ]
        result["questions"] = list(raw.get("questions") or [])
    return result


def audit_view(
    project: str,
    raw: dict[str, Any],
    *,
    view: str,
    cursor: str | None,
    limit: int | None,
) -> dict[str, Any]:
    """Build progressive audit responses while preserving raw opt-in."""

    selected = normalize_view(view)
    selector = ResourceSelector(project=project, type="audit", id=project)
    if selected == "raw":
        return {
            "resource": selector.as_dict(),
            "version": 0,
            "view": "raw",
            "data": raw,
        }
    if selected == "schema":
        schemas = _response_schemas(selector, context="audit")
        return {
            "resource": selector.as_dict(),
            "version": 0,
            "view": "schema",
            "schema_version": RESPONSE_SCHEMA_VERSION,
            "response_schema": schemas["schema"],
            "response_schemas": schemas,
        }
    findings = list(raw.get("findings") or [])
    counts = raw.get("finding_counts") or {
        "total": len(findings),
        "by_severity": {},
        "by_category": {},
        "by_code": {},
    }
    errors = [
        {
            key: item.get(key)
            for key in ("category", "code", "message", "slug", "path")
            if item.get(key) not in (None, "")
        }
        for item in findings
        if item.get("severity") == "error"
    ]
    summary = {
        "resource": selector.as_dict(),
        "version": 0,
        "view": selected,
        "title": f"{project} audit",
        "summary": (
            f"{raw.get('conformant', 0)}/{raw.get('checked', 0)} conformant; "
            f"{counts.get('total', len(findings))} findings."
        ),
        "state": {
            "checked": raw.get("checked", 0),
            "conformant": raw.get("conformant", 0),
            "finding_counts": counts,
        },
        "blocking": errors,
        "open_decisions": [],
        "next": None,
        "warnings": [],
    }
    if selected == "summary":
        return summary
    if selected == "history":
        raise ViewRequestError(
            "invalid_view",
            "Audit resources do not have a history view.",
            "Use summary, detail, raw, or schema.",
        )
    page, pagination = paginate(findings, cursor=cursor, limit=limit)
    summary["findings"] = page
    summary["pagination"] = pagination
    summary["violations"] = list(raw.get("violations") or [])
    return summary


def _roadmap_finding_counts(findings: list[dict[str, Any]]) -> dict[str, Any]:
    by_severity: dict[str, int] = {}
    for finding in findings:
        severity = str(finding.get("severity") or "unknown")
        by_severity[severity] = by_severity.get(severity, 0) + 1
    return {"total": len(findings), "by_severity": by_severity}


def _pending_plan_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Project one pending roadmap row into the compact summary shape.

    The row is already computed, so this selects and renames rather than
    re-deriving: ``impl`` is the row's own progress fraction, the blocking ids
    are the ids the row already carries, and the section ids come from the
    row's own declaration projection. Nothing here computes a fact the report
    did not answer, which is what keeps this summary and the detail view from
    disagreeing.
    """

    blocking: set[str] = set()
    for key in (
        "explicit_blockers",
        "held_blockers",
        "gate_blockers",
        "decision_blockers",
    ):
        for blocker in row.get(key) or []:
            if isinstance(blocker, Mapping) and (
                identifier := str(blocker.get("id") or "").strip()
            ):
                blocking.add(identifier)
    for dependency in row.get("depends_on") or []:
        if not isinstance(dependency, Mapping) or dependency.get("satisfied"):
            continue
        reference = str(dependency.get("slug") or dependency.get("ref") or "").strip()
        if reference:
            blocking.add(reference)
    try:
        impl = round(float(row.get("progress_pct") or 0.0) / 100.0, 3)
    except (TypeError, ValueError):
        impl = 0.0
    return {
        "slug": str(row.get("slug") or ""),
        "status": str(row.get("status") or ""),
        "impl": impl,
        "ready": bool(row.get("ready")),
        "blocking": sorted(blocking),
        "implementable_sections": list(row.get("implementable_sections") or []),
    }


def _roadmap_project_summary(raw: dict[str, Any]) -> dict[str, Any]:
    from reckon.roadmap import waiting_decision_rows

    findings = [
        item for item in raw.get("wiring_findings") or [] if isinstance(item, dict)
    ]
    completion = raw.get("completion") or {}
    schedule = raw.get("schedule") or {}
    dependency_ready = len(raw.get("ready_now") or [])
    dependency_blocked = len(raw.get("blocked") or [])
    dependency_deferred = len(raw.get("deferred") or [])
    summary = {
        "project": raw.get("project", ""),
        "completion": {
            key: completion.get(key, 0)
            for key in (
                "plans",
                "completed",
                "pending",
                "lifecycle_completion_pct",
                "implementation_pct",
            )
        },
        "ready": dependency_ready,
        "blocked": dependency_blocked,
        "deferred": dependency_deferred,
        "dependency_readiness": {
            "ready": dependency_ready,
            "blocked": dependency_blocked,
            "deferred": dependency_deferred,
        },
        "schedule_readiness": {
            key: schedule.get(key)
            for key in (
                "configured",
                "configuration_key",
                "window_sprints",
                "horizon_depth",
                "open_sprints",
                "earliest_open_sprint",
                "ready_sprints",
                "ready",
                "deferred",
            )
        },
        "finding_counts": _roadmap_finding_counts(findings),
    }
    waiting_decisions = waiting_decision_rows(raw)
    summary["open_decisions"] = waiting_decisions
    summary["open_decision_count"] = len(waiting_decisions)
    sprint_rows = list(raw.get("summary_sprints") or [])
    if sprint_rows:
        summary["summary_sprints"] = sprint_rows
    scope = raw.get("scope")
    if isinstance(scope, Mapping) and str(scope.get("sprint") or "").strip():
        summary["pending_plans"] = [
            _pending_plan_row(row)
            for row in raw.get("pending_work") or []
            if isinstance(row, Mapping)
        ]
    return summary


def normalize_roadmap_view(view: str | None) -> str:
    """Return the roadmap view a request names, or raise on one outside them.

    Does no I/O, so a caller judging a request's arguments can ask what this
    read accepts without first building the report: the same function is called
    by :func:`roadmap_view` once it has the raw report in hand, so the accepted
    set is one fact rather than a declaration beside its own validator.
    """

    selected = normalize_view(view)
    if selected not in ROADMAP_VIEW_NAMES:
        raise ViewRequestError(
            "invalid_view",
            "Roadmaps support summary, detail, or raw views.",
            "Use summary for counts, detail for paginated findings, or raw.",
        )
    return selected


def roadmap_view(
    raw: dict[str, Any],
    *,
    view: str,
    cursor: str | None,
    limit: int | None,
) -> dict[str, Any]:
    """Build compact, paginated roadmap views while preserving raw opt-in."""

    selected = normalize_roadmap_view(view)
    project = str(raw.get("project") or "")
    if selected == "raw":
        return {"project": project, "view": "raw", "data": raw}

    if project == "*":
        reports = [item for item in raw.get("projects") or [] if isinstance(item, dict)]
        projects = [_roadmap_project_summary(report) for report in reports]
        result: dict[str, Any] = {
            "project": "*",
            "view": selected,
            "portfolio": raw.get("portfolio") or {},
            "projects": projects,
        }
        if selected == "summary":
            return result
        findings = [
            {"project": report.get("project", ""), **finding}
            for report in reports
            for finding in report.get("wiring_findings") or []
            if isinstance(finding, dict)
        ]
        page, pagination = paginate(findings, cursor=cursor, limit=limit)
        result["findings"] = page
        result["finding_counts"] = _roadmap_finding_counts(findings)
        result["pagination"] = pagination
        return result

    if selected == "summary":
        return {
            "project": project,
            "view": "summary",
            **_roadmap_project_summary(raw),
            "critical_path": raw.get("critical_path") or {},
        }

    findings = [
        item for item in raw.get("wiring_findings") or [] if isinstance(item, dict)
    ]
    page, pagination = paginate(findings, cursor=cursor, limit=limit)
    result: dict[str, Any] = {
        "project": project,
        "view": "detail",
        **_roadmap_project_summary(raw),
    }
    result.setdefault(
        "pending_plans",
        [
            _pending_plan_row(row)
            for row in raw.get("pending_work") or []
            if isinstance(row, Mapping)
        ],
    )
    result["critical_path"] = raw.get("critical_path") or {}
    result["wiring_findings"] = page
    result["pagination"] = pagination
    return result


def _portfolio_row_view(row: Mapping[str, Any], view: str) -> dict[str, Any]:
    """Project one portfolio row, reducing only the coverage runs in summary.

    A row is already flat and already ranked, so the projection is a selection
    rather than a re-derivation: nothing here computes a figure the report did
    not answer, which is what keeps this view and any other reader of the same
    report from disagreeing.
    """
    rendered = dict(row)
    if view == "summary":
        coverage = row.get("coverage")
        if isinstance(coverage, Mapping):
            rendered["coverage"] = {
                key: value for key, value in coverage.items() if key != "runs"
            }
    return rendered


def portfolio_view(
    report: Mapping[str, Any],
    *,
    view: str | None = None,
    cursor: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Render the cross-project portfolio, one row per mounted project.

    The report arrives already ranked by uncovered critical hours descending
    and already carrying every column, so this view selects and paginates
    rather than deriving: ``summary`` returns the ranked table with each row's
    coverage reduced to its counts, ``detail`` keeps the coverage runs that
    explain which run stands on which path plan, and ``raw`` returns the report
    unchanged for a reader that wants the lossless answer.
    """
    selected = normalize_view(view)
    if selected not in {"summary", "detail", "raw"}:
        raise ViewRequestError(
            "invalid_view",
            "Portfolios support summary, detail, or raw views.",
            "Use summary for the ranked table, detail for coverage runs, or raw.",
        )
    rows = [row for row in report.get("rows") or [] if isinstance(row, Mapping)]
    if selected == "raw":
        return {"project": "*", "view": "raw", "data": dict(report)}
    page, pagination = paginate(list(rows), cursor=cursor, limit=limit)
    return {
        "project": "*",
        "view": selected,
        "columns": list(report.get("columns") or ()),
        # The totals are the report's own, so a paginated page states the fleet
        # figure rather than the page's sum — a caller reading the first page
        # of a large fleet must not mistake a page total for the fleet total.
        "totals": {
            "projects": report.get("projects", len(rows)),
            "live_width": report.get("live_width", 0),
            "unreconciled_runs": report.get("unreconciled_runs", 0),
            "uncovered_critical_hours": report.get("uncovered_critical_hours", 0.0),
        },
        "errors": list(report.get("errors") or []),
        "rows": [_portfolio_row_view(row, selected) for row in page],
        "pagination": pagination,
    }


#: Every read view the crew surface serves, in the order its help lists them.
#: This is the one registry: :func:`serve_crew_view` refuses any name outside
#: it, and the crew MCP tool's own gate compares its surface against it.
CREW_VIEWS: tuple[str, ...] = (
    "summary",
    "flight",
    "live",
    "scopes",
    "drain",
    "queue",
    "records",
    "ledger",
    "budget",
    "lanes",
    "routing",
    "directory",
    "fleet",
    "runs",
    "forgotten",
    "obligations",
    "models",
    "velocity",
    "scores",
    "review-need",
    "plan-review",
    "findings",
    "decisions",
)


def crew_view_names() -> tuple[str, ...]:
    """The views :func:`serve_crew_view` serves, in help order."""

    return CREW_VIEWS


def persisted_items(project: str | None, *, plan: str | None = None) -> list[dict]:
    """A project's persisted-item records, optionally for one plan.

    The records view lists them beside the run rows a report is derived from, so
    a reader seeing a run's report also sees what was deliberately kept out of
    it. A project that is not mounted has no records to read and answers with
    none rather than failing the whole view.
    """

    if not names_one_project(project):
        return []
    from reckon import flight as flight_module
    from reckon.crew import persist

    try:
        docs = flight_module.mounted_project_docs().get(project)
    except (OSError, ValueError):
        return []
    if docs is None:
        return []
    try:
        return persist.read_persisted(project, plan=plan, docs_dir=docs)
    except (OSError, ValueError):
        return []


def crew_view_refusal_detail() -> str:
    """The refusal for a view outside :data:`CREW_VIEWS`, naming every view served.

    The names are composed from the registry rather than written out, so a view
    added to :data:`CREW_VIEWS` is named by the refusal without a second edit,
    and one removed from the registry is no longer named.
    """

    named = ", ".join(CREW_VIEWS[:-1]) + " or " + CREW_VIEWS[-1]
    return (
        f"view must be {named}; lanes is the endpoint quota view, routing is the "
        "cross-ledger cost view, runs is the compact joined view, scores is the "
        "per-dimension review view, velocity is the delivery-rate view, and fleet "
        "is the cross-project view; plan-review reads a plan review and its "
        "unanswered findings; findings reads stored review findings grouped by "
        "the repository path they name; forgotten is the terminal unpromoted "
        "runs whose session nobody has followed or dispatched for; queue is where the "
        "waiting requests, reviews and promotions stand in the order admission "
        "launches by, with each session's priority budget"
    )


def crew_view_name(view: str) -> str:
    """Return a served crew view, or raise on one outside the registry.

    Does no I/O, so a caller judging a request's arguments refuses from the
    argument alone. :func:`serve_crew_view` applies the same check before it
    reads anything, and both call this function, so the registry is the only
    place the accepted set is written down.
    """

    if view not in CREW_VIEWS:
        raise ViewRequestError("invalid_view", crew_view_refusal_detail())
    return view


def names_one_project(project: str | None) -> bool:
    """Whether a read names the one project a change set can bound.

    ``None``, ``"*"`` and a ``graph:`` selector each span projects. A change
    set is composed from one project's plan history and one producer's
    transition stream, so a cross-project read has no window to bound; it is
    answered with the reason rather than with a set narrower than the read.
    """

    if not project:
        return False
    return project != "*" and not project.startswith("graph:")


def with_change_set(
    answer: dict[str, Any],
    project: str | None,
    since: str | None,
    checkout_path: str | None,
) -> dict[str, Any]:
    """Attach the change set a caller asked for with ``since``.

    Both the roadmap tool and the ``crew`` views call this, so a window asked
    for on either surface is answered the same way, for the same arguments and
    the same scope. A read that names no window is returned untouched: it asked
    no question about a window, and no view should grow keys its caller did not
    request.

    A window that cannot be composed is reported in the change set's own
    ``error`` field rather than failing the read: the document it rides on is
    still correct, and a reader that asked for the window learns why it is
    absent instead of reading an empty set as "nothing changed".
    """

    if since is None:
        return answer
    from reckon import change_set as change_set_module

    if not names_one_project(project):
        observed = change_set_module.observed_now()
        answer["observed_at"] = observed
        answer["change_set"] = {
            "project": project,
            "since": since,
            "observed_at": observed,
            "full": False,
            "sections": [],
            "newly_ready": [],
            "runs": [],
            "error": "cross_project",
        }
        return answer
    try:
        composed = change_set_module.change_set(project, since, repo=checkout_path)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        composed = {
            "project": project,
            "since": since,
            "observed_at": change_set_module.observed_now(),
            "full": False,
            "sections": [],
            "newly_ready": [],
            "runs": [],
            "error": f"{type(exc).__name__}: {exc}",
        }
    answer["observed_at"] = composed.get("observed_at")
    answer["change_set"] = composed
    return answer


def _scope_owner(claim: Mapping[str, Any]) -> dict[str, Any]:
    """One claim owner in the read model, always carrying its verdict.

    A claim that arrives without a verdict is listed as binding, the same answer
    the read model defaults to and the rule gives a pointer whose worker is not
    yet recorded; a reader must never have to guess the absence.
    """

    owner: dict[str, Any] = {
        "run_id": claim["run_id"],
        "node": claim["node"],
        "declared_path": claim["declared_path"],
        "binding": bool(claim.get("binding", True)),
        "disposition_reason": str(claim.get("disposition_reason", "")),
    }
    if claim.get("derived_from") is not None:
        owner["derived_from"] = claim["derived_from"]
    return owner


def _scopes_requested_path(path: str | None, repo: Path) -> str | None:
    """Resolve the path a scopes read is narrowed to, repository-relative.

    A caller names the file it is asking about in whatever form it holds it, so
    an absolute path inside the checkout and a relative one resolve to the same
    spelling. A path that resolves outside the checkout names nothing this
    registry holds, and is refused rather than read as an empty claim set.
    """

    if path is None or not str(path).strip():
        return None
    normalized = _repository_relative_scope(str(path), repo)
    if normalized is None:
        raise ViewRequestError(
            "invalid_path",
            f"path {path!r} resolves outside the repository {str(repo)!r}.",
            "Name a file or directory inside the project's checkout.",
        )
    return normalized


def _narrow_scopes(answer: dict[str, Any], requested: str) -> dict[str, Any]:
    """Answer only the claims that contain the named path or lie inside it.

    Containment is judged by path components, the rule the dispatch scope check
    applies to two declared scopes, so a claim on a directory and a claim on a
    file beneath it both answer for that path. The owners and their verdicts
    travel with each claim, and nothing else is trimmed: this is the exact
    answer for one path, so a reader can rely on its completeness.
    """

    claim_map = {
        claim_path: owners
        for claim_path, owners in answer["claim_map"].items()
        if _scopes_overlap(claim_path, requested)
    }
    claims = [claim for claim in answer["claims"] if claim["path"] in claim_map]
    return {
        **answer,
        "path": requested,
        "claims": claims,
        "claim_map": claim_map,
        "claim_count": len(claims),
        "path_count": len(claim_map),
        "owner_count": len({claim["run_id"] for claim in claims}),
    }


def _fit_scopes(
    answer: dict[str, Any],
    *,
    limit: int | None,
    cursor: str | None,
) -> dict[str, Any]:
    """Return one page of the claim map that fits the view's row.

    The claim map is the part of this read that grows with the project, and the
    default call asks about no path, so the default answer is one page of held
    paths with their owners, the totals behind the page, and the arguments that
    reach the rest. The page is measured against the view's own row and
    shortened until it fits, because a kept path carries an unbounded number of
    owners.

    EVERY PAGE THAT RETURNS A CURSOR MOVES PAST AT LEAST ONE PATH. It is not
    enough to drop entries until the answer fits: a single path whose owners
    alone fill the row would leave the page empty at the offset it was asked
    for, and a caller following the cursor would read that same empty page
    forever. The first path of a page is therefore always returned — whole when
    it fits, and otherwise shortened to its owners' summary fields with the
    omitted count named in ``over_budget_paths`` — so each step advances the
    cursor by at least one path and the walk terminates.
    """

    from reckon import mcp_budget as mcp_budget_module

    budget = mcp_budget_module.view_budget("crew", {"view": "scopes"}) or 0
    claim_map = answer["claim_map"]
    claims = answer["claims"]
    paths = sorted(claim_map)
    page, _pagination = paginate(paths, cursor=cursor, limit=limit)
    offset = paths.index(page[0]) if page else len(paths)

    narrow_with: list[dict[str, Any]] = []
    if paths:
        # A claim can name a path outside the checkout — a stored record a
        # review holds — and that spelling is refused by the narrowing read, so
        # the example offered is one this read can answer.
        example = next(
            (path for path in paths if not Path(path).is_absolute()),
            "<file-or-directory>",
        )
        narrow_with.append({"argument": "path", "value": example})
    narrow_with.append({"argument": "candidates", "value": "<fewer candidate nodes>"})

    #: The owner fields a shortened entry keeps: who holds the path and whether
    #: the claim binds. The prose reason is what makes a row large, and a reader
    #: who needs it asks for that path directly.
    summary_fields = ("run_id", "node", "declared_path", "binding")

    def render(
        page_paths: list[str], shortened: Mapping[str, list[dict[str, Any]]]
    ) -> dict[str, Any]:
        page_claims: list[dict[str, Any]] = []
        for path in page_paths:
            if path in shortened:
                page_claims.extend({**owner, "path": path} for owner in shortened[path])
            else:
                page_claims.extend(claim for claim in claims if claim["path"] == path)
        reached = offset + len(page_paths)
        payload: dict[str, Any] = {
            **answer,
            "claim_map": {
                path: (shortened[path] if path in shortened else claim_map[path])
                for path in page_paths
            },
            "claims": page_claims,
            "summary": {
                "claims": len(claims),
                "paths": len(paths),
                "runs": len({claim["run_id"] for claim in claims}),
                "binding": sum(1 for claim in claims if claim.get("binding", True)),
                "non_binding": sum(
                    1 for claim in claims if not claim.get("binding", True)
                ),
                "returned_paths": len(page_paths),
                "returned_claims": len(page_claims),
            },
            "narrow_with": narrow_with,
            "pagination": {
                "count": len(page_paths),
                "total": len(paths),
                "next_cursor": _cursor(reached) if reached < len(paths) else None,
            },
        }
        if shortened:
            payload["over_budget_paths"] = [
                {
                    "path": path,
                    "owners": len(claim_map[path]),
                    "owners_returned": len(shortened[path]),
                    "owners_omitted": len(claim_map[path]) - len(shortened[path]),
                }
                for path in page_paths
                if path in shortened
            ]
            payload["summary"]["shortened_paths"] = len(shortened)
        return payload

    def fits(payload: Mapping[str, Any]) -> bool:
        return mcp_budget_module.serialised_characters(payload) <= budget

    kept: list[str] = []
    shortened: dict[str, list[dict[str, Any]]] = {}
    for path in page:
        trial = render([*kept, path], shortened)
        if fits(trial):
            kept.append(path)
            continue
        if kept:
            break
        # This page's first path does not fit whole. Return it shortened rather
        # than empty, so the cursor the caller is handed moves past it.
        owners = [
            {field: owner[field] for field in summary_fields if field in owner}
            for owner in claim_map[path]
        ]
        while owners and not fits(render([path], {path: owners})):
            owners.pop()
        shortened[path] = owners
        kept.append(path)
        break
    return render(kept, shortened)


def run_inbox_messages(run_id: str) -> dict[str, Any] | None:
    """One run's inbox, split into what is still waiting and what became of it.

    A message written by ``crew tell`` sits unclaimed until the run's next tool
    call, so a coordinator looking at the run needs to know whether its
    instruction is still queueing or already in front of the worker. Both halves
    read the run's own directory: the same store the hook claims from, so this
    answer cannot disagree with the delivery. A message the hook could not hand
    over is listed under ``failed`` and never under ``delivered``: the two are
    different outcomes and a coordinator that cannot tell them apart reads a
    lost instruction as a received one. ``None`` when the run has no live
    pointer or no manifest to locate that directory from — an ended run's
    directory is not what this view is for.
    """
    from reckon.crew import runs as runs_module
    from reckon.hooks import worker_inbox

    try:
        pointer = runs_module.read_pointer(run_id)
    except Exception:  # noqa: BLE001 - an unknown run is an absent inbox, not an error
        return None
    manifest_path = (pointer or {}).get("manifest_path")
    if not manifest_path:
        return None
    run_directory = Path(manifest_path).expanduser().parent
    unclaimed = [
        entry
        for entry in (
            _unclaimed_message(path)
            for path in worker_inbox.pending_messages(run_directory)
        )
        if entry is not None
    ]
    return {
        "unclaimed": unclaimed,
        "unclaimed_count": len(unclaimed),
        "unreadable_count": sum(1 for entry in unclaimed if entry.get("unreadable")),
        "delivered": worker_inbox.delivered_receipts(run_directory),
        "failed": worker_inbox.failed_receipts(run_directory),
    }


def _unclaimed_message(path: Path) -> dict[str, Any] | None:
    """One waiting message as the view reports it, or None if it just went.

    Listing and reading are two steps, and the hook's claim is a rename that can
    land between them: the message is then delivered, not lost, and its receipt
    appears in the same answer. Reporting the race as an error would fail a
    coordinator's read of a run whose delivery was working.

    Only the vanished file is that race. Any other read failure names a message
    that is still queued and cannot be shown, which is a state the coordinator
    must be able to see: it is reported as present and unreadable rather than
    dropped, because a message that disappears from the view is indistinguishable
    from one that was never written.
    """
    entry: dict[str, Any] = {"message": path.name}
    try:
        entry["bytes"] = path.stat().st_size
        entry["text"] = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    except OSError as exc:
        entry["unreadable"] = f"{type(exc).__name__}: {exc}"
    return entry


def serve_crew_view(
    view: str = "summary",
    *,
    project: str | None = None,
    checkout_path: str | None = None,
    plan: str | None = None,
    path: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    candidates: list[dict[str, Any]] | None = None,
    session: str | None = None,
    run_id: str | None = None,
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
    refresh: bool = False,
) -> dict[str, Any]:
    """Serve one crew read view for a project, a checkout or the workstation's fleet.

    This is the single implementation behind both surfaces: the crew MCP tool's
    ``view`` parameter and the ``crew view`` CLI verb call it with the same
    arguments and receive the same document, so a script that reads through the
    transport and a coordinator that reads through the tool cannot disagree
    about one view.

    ``fleet`` and ``directory`` answer without a project — the first reads every
    mounted checkout's compact rollup, the second every live coordinator
    ownership across the workstation. Every other view needs a project, and an
    unrecognised name is refused with the accepted set named.

    ``phase`` and ``mine`` narrow the ``live`` view: ``phase`` keeps the live
    pointers in one phase, and ``mine`` keeps the runs dispatched by the calling
    session, so ``mine`` needs ``session``, because ownership is a comparison.
    """

    from reckon import budget as budget_module
    from reckon import capabilities as capabilities_module
    from reckon import crew as crew_module
    from reckon import fleet_index
    from reckon import flight as flight_module
    from reckon import ledger as ledger_module
    from reckon import velocity as velocity_module
    from reckon._store import (
        _docs_dir_for_project,
        _resolve_html_file,
        _state_root,
        read_plan,
    )
    from reckon.crew import obligation_snapshot as snapshot_module
    from reckon.crew import obligations as obligations_module
    from reckon.crew.directory import DirectoryError
    from reckon.crew.directory import directory as crew_directory
    from reckon.crew.query import RunQueryError, project_live_rows
    from reckon.crew.query import runs_view as crew_runs_view
    from reckon.crew.runs import project_watch_visibility
    from reckon.mcp_deadlines import _stale_plan_review
    from reckon.project_state import ProjectStateError
    from reckon.serve import load_mounts

    if view == "decisions":
        from reckon.crew.lead_decisions import read_decisions

        try:
            return read_decisions(project)
        except (OSError, ValueError, TypeError) as exc:
            return {
                "ok": False,
                "error": "decision_error",
                "view": view,
                "detail": str(exc),
            }
    if view == "fleet":
        try:
            return {
                "ok": True,
                "view": view,
                "projects": fleet_index.collect_project_rows(
                    load_mounts(), state_root=_state_root()
                ),
            }
        except (OSError, ProjectStateError, ValueError) as exc:
            return {
                "ok": False,
                "error": "crew_error",
                "view": view,
                "detail": str(exc),
            }
    if view == "directory":
        try:
            payload = crew_directory(
                project,
                run_id=run_id,
                node_id=node,
                fields=fields,
                ready_idle=True,
            )
            if run_id or node:
                # A selection resolves one run rather than listing rows, so it
                # is answered whole; paging it would report a page of one.
                return payload
            page, pagination = paginate(
                payload["coordinators"], cursor=cursor, limit=limit
            )
            payload["coordinators"] = page
            payload["page"] = pagination
            return payload
        except (DirectoryError, RunQueryError) as exc:
            return {
                "ok": False,
                "error": "directory_error",
                "project": project,
                "detail": str(exc),
            }
        except ViewRequestError as error:
            return error_response(
                error.code, error.message, operation="read", hint=error.hint
            )
    if not project:
        return {
            "ok": False,
            "error": "missing_project",
            "detail": "crew read views need project",
        }
    try:
        view = crew_view_name(view)
    except ViewRequestError as error:
        # The contract the MCP pre-flight answers through as well, so one
        # malformed view reads the same whichever surface refused it.
        return error_response(
            error.code, error.message, operation="read", hint=error.hint
        )
    if view == "models":
        from reckon.crew.model_catalogue import model_notices

        return model_notices(project, refresh=refresh, checkout_path=checkout_path)
    if view == "findings":
        from reckon.crew import findings as findings_module

        try:
            payload = findings_module.findings_by_path(
                project, path=path, root=checkout_path
            )
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "error": "crew_error",
                "view": view,
                "detail": str(exc),
            }
        return _paged_findings(payload, view, cursor=cursor, limit=limit)
    if view == "plan-review":
        from reckon.crew import plan_review

        if since is not None:
            # With a window, the view folds the committed records into the
            # per-plan day summary; ``plan`` narrows that fold, so it is no
            # longer required and the flat read below keeps it so.
            try:
                summary = plan_review.review_day_summary(
                    project,
                    since=since,
                    until=until if until is not None else datetime.now(UTC).isoformat(),
                    plan=plan,
                )
            except (OSError, ValueError) as exc:
                return {
                    "ok": False,
                    "error": "crew_error",
                    "view": view,
                    "detail": str(exc),
                }
            return {"day_summary": summary}

        if not plan:
            return {
                "ok": False,
                "error": "missing_plan",
                "detail": "plan-review needs project and plan",
            }
        try:
            plan_path = _resolve_html_file(project, plan, artifact_type="plan")
            record = plan_review.read_plan_review(
                project, plan, plan=plan_path if plan_path is not None else ""
            )
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "error": "crew_error",
                "view": view,
                "detail": str(exc),
            }
        # The newest record answers what the plan's content is reviewed
        # against; the findings a plan still owes are read from every live
        # review, because a design review's stay live beside a later content
        # review's. ``unanswered`` is the union of those, and the per-review
        # rows name the record each id is answered on.
        unanswered_by_review = plan_review.unanswered_by_review(
            project, plan, plan_path=plan_path
        )
        unanswered: list[str] = []
        for row in unanswered_by_review:
            for finding_id in row["finding_ids"]:
                if finding_id not in unanswered:
                    unanswered.append(finding_id)
        payload = {
            "record": record,
            "unanswered": unanswered,
            "unanswered_by_review": unanswered_by_review,
            "delivered": plan_review.delivered_reports(project, plan),
        }
        if record is None:
            stale = _stale_plan_review(project, plan)
            if stale is not None:
                payload["stale_review"] = {
                    "plan_version": stale[0],
                    "detail": stale[1],
                }
        return payload
    try:
        if view == "obligations":
            if not session:
                return {
                    "ok": False,
                    "error": "missing_session",
                    "project": project,
                    "detail": (
                        "obligations are derived for one coordinator session; "
                        "pass the session id given to crew dispatch"
                    ),
                }
            # The station computes a session's duties once per change, and the
            # prompt hook reads that answer rather than deriving the fleet on
            # every opening. This read answers the same way: the station's
            # answer when it holds a fresh one, and the derivation when the
            # station holds none or its heartbeat has stopped, so a stopped
            # station never passes its last answer off as current.
            station = snapshot_module.read_station_answer(project, session)
            if station is None:
                session = obligations_module.resolve_obligation_session(
                    project, session
                )
                station = snapshot_module.read_station_answer(project, session)
            if station is not None and not station.get("stale"):
                # The held answer is computed once per station tick and can be
                # minutes old, so a duty whose run has since released its live
                # pointer is settled here rather than waiting for the next tick.
                held = snapshot_module.without_departed_run_duties(station["payload"])
                return {
                    "ok": True,
                    "view": view,
                    "project": held.get("project", project),
                    "session": held.get("session", session),
                    "obligations": obligations_module.project_run_rows(
                        held.get("obligations") or (),
                        fields=fields,
                        view="obligations",
                        vocabulary=obligations_module.DUTY_ROW_FIELDS,
                    ),
                    "acknowledged": obligations_module.project_run_rows(
                        held.get("acknowledged") or (),
                        fields=fields,
                        view="obligations",
                        vocabulary=obligations_module.DUTY_ROW_FIELDS,
                    ),
                    "summary": dict(held.get("summary") or {}),
                }
            return {
                "ok": True,
                "view": view,
                **obligations_module.obligations(project, session, fields=fields),
            }
        if view == "velocity":
            # The window parsing, the mount resolution, the default summary and
            # the paging of the cells live in one function, so this read and the
            # command line's serve the same payload for the same window.
            return velocity_module.view(
                project,
                since=since,
                until=until,
                checkout_path=checkout_path,
                fields=fields,
                limit=limit,
                cursor=cursor,
            )
        if view == "runs":
            payload = crew_runs_view(
                project,
                run_id=run_id,
                checkout_path=checkout_path,
                source=source,
                scope=scope,
                node=node,
                plan=plan,
                section=section,
                session=session,
                member=member,
                classification=classification,
                resumable=resumable,
                newest_per_node=newest_per_node,
                fields=fields,
                limit=limit,
            )
            # A named run also answers what is still waiting to reach it, so a
            # coordinator reading one run sees its queued message rather than
            # having to open the inbox on disk to find out.
            inbox = run_inbox_messages(run_id) if run_id else None
            if inbox is not None:
                payload = {**payload, "inbox": inbox}
            return payload
        if view == "scopes":
            docs_dir = _docs_dir_for_project(project, checkout_path)
            if docs_dir is None:
                raise crew_module.CrewError(
                    f"project {project!r} has no readable docs directory"
                )
            repo_root = (
                Path(checkout_path).expanduser().resolve()
                if checkout_path is not None
                else docs_dir.parent
            )
            index_data, _version = read_plan(project, "index", checkout_path)
            projects = index_data.get("projects") or []
            manifest = projects[0] if projects and isinstance(projects[0], dict) else {}
            planned = crew_module.plan_scope_lanes(
                candidates or [],
                project=project,
                repo=repo_root,
                derivations=manifest.get("derivations") or {},
            )
            claim_map: dict[str, list[dict[str, Any]]] = {}
            for claim in planned["claims"]:
                claim_map.setdefault(claim["path"], []).append(_scope_owner(claim))
            answer: dict[str, Any] = {
                **planned,
                "ok": True,
                "project": project,
                "view": view,
                "repository": str(repo_root),
                "claims": list(planned["claims"]),
                "claim_map": claim_map,
            }
            try:
                narrowed = _scopes_requested_path(path, repo_root)
                if narrowed is not None:
                    return _narrow_scopes(answer, narrowed)
                return _fit_scopes(answer, limit=limit, cursor=cursor)
            except ViewRequestError as error:
                return error_response(
                    error.code, error.message, operation="read", hint=error.hint
                )
        if view == "budget":
            config = flight_module.resolve(project, checkout_path=checkout_path).config
            return {
                "ok": True,
                "view": view,
                **budget_module.preflight(
                    project,
                    config,
                    root=checkout_path,
                    windows=budget_module.recorded_windows(
                        project, config, root=checkout_path
                    ),
                    document_path=budget_module.published_document_path(),
                    ready=candidates or [],
                ),
            }
        if view == "lanes":
            config = flight_module.resolve(project, checkout_path=checkout_path).config
            mounted = flight_module.mounted_project_docs()
            ledger_sources: dict[str, str | None] = {
                mounted_project: str(docs_dir.parent)
                for mounted_project, docs_dir in mounted.items()
            }
            ledger_sources[project] = checkout_path or ledger_sources.get(project)
            runs = [
                record
                for mounted_project, repository in ledger_sources.items()
                for record in ledger_module.runs(mounted_project, repository)
            ]
            runs.extend(crew_module.list_live())
            return {
                "ok": True,
                "project": project,
                "view": view,
                **crew_lanes_view(config, runs, session=session),
            }
        if view == "routing":
            try:
                routing = capabilities_module.routing_surface(
                    project, checkout_path=checkout_path
                )
            except (OSError, ValueError) as exc:
                return {
                    "ok": False,
                    "error": "crew_error",
                    "project": project,
                    "detail": str(exc),
                }
            return {
                "ok": True,
                "project": project,
                "view": view,
                **routing,
            }
        if view == "flight":
            return {
                "ok": True,
                "project": project,
                "view": view,
                **flight_module.flight_report(project, checkout_path=checkout_path),
            }
        if view == "live":
            if mine and session is None:
                return {
                    "ok": False,
                    "error": "missing_session",
                    "project": project,
                    "detail": (
                        "mine keeps only the rows a session owns, so it needs "
                        "the session id given to crew dispatch; without one "
                        "there is nobody to compare against"
                    ),
                }
            # The project's whole live set, read once. The filters below narrow
            # which rows this read renders, but a row's classification still
            # consults the whole set: whether another live run stands as its
            # review is a fact about the project, and the review run is exactly
            # what the narrowing drops.
            project_pointers = [
                record
                for record in crew_module.list_live()
                if str(record.get("project") or "") == project
            ]
            live_records = project_pointers
            # `phase` and `mine` are the `live` view's two pointer filters: both
            # narrow the pointers themselves, before classification, so the
            # rows that remain are the ones the caller asked for. `mine`
            # compares the pointer's own session, so a row belongs to the caller
            # exactly when that session is the caller's.
            if phase is not None:
                live_records = [
                    record
                    for record in live_records
                    if str(record.get("phase") or "") == phase
                ]
            if mine:
                live_records = [
                    record
                    for record in live_records
                    if str(record.get("session") or "") == session
                ]
            # `session` is what turns a project-wide read into this session's
            # read: it marks which rows are the caller's own where several
            # coordinators share a project, and it is the only way the watcher
            # block can answer whether this caller will be told anything.
            # `fields` narrows each row to what was asked for, so a caller
            # reading one fact no longer receives the whole classification.
            runs = project_live_rows(
                live_records,
                fields=fields,
                session=session,
                pointers=project_pointers,
            )
            return with_change_set(
                {
                    "ok": True,
                    "project": project,
                    "view": view,
                    "session": session,
                    "watcher": project_watch_visibility(project, session=session),
                    "runs": runs,
                },
                project,
                since,
                checkout_path,
            )
        if view == "forgotten":
            from reckon.crew import forgotten_runs as forgotten_module

            return {
                "ok": True,
                "project": project,
                "view": view,
                **forgotten_module.forgotten_runs_view(project),
            }
        if view == "drain":
            return {
                "ok": True,
                "view": view,
                **crew_module.drain(project, session=session),
            }
        if view == "queue":
            from reckon.crew import queue_view as queue_view_module

            return queue_view_module.queue_view(
                project, session=session, checkout_path=checkout_path
            )
        if view == "ledger":
            data, version = ledger_module.load(project, checkout_path)
            return {
                "ok": True,
                "project": project,
                "view": view,
                "version": version,
                "path": str(ledger_module.ledger_path(project, checkout_path)),
                **data,
            }
        if view == "records":
            runs, version = ledger_module.read_records(
                project,
                checkout_path,
                plan=plan,
                since=since,
                limit=limit,
            )
            return {
                "ok": True,
                "project": project,
                "view": view,
                "version": version,
                "path": str(ledger_module.ledger_path(project, checkout_path)),
                "runs": runs,
                "persisted": persisted_items(project, plan=plan),
            }
        if view == "review-need":
            # The shadow records what each further code review was predicted to
            # find and what it found. Nothing is skipped on it, so this view is
            # the whole of what a decision to skip would rest on.
            from reckon.crew import review_need as review_need_module

            return {
                "ok": True,
                "project": project,
                "view": view,
                **review_need_module.shadow_view(project),
            }
        if view == "scores":
            # The committed rows are the only input: the reader is
            # :func:`reckon.ledger.review_scores`, so a row whose review was
            # never stored is left out here rather than turned into zeros.
            runs, version = ledger_module.read_records(
                project,
                checkout_path,
                plan=plan,
                since=since,
                limit=limit,
            )
            return {
                "ok": True,
                "project": project,
                "view": view,
                "version": version,
                "path": str(ledger_module.ledger_path(project, checkout_path)),
                "scores": ledger_module.review_scores(
                    runs,
                    plan=plan,
                    node=node,
                    run_id=run_id,
                ),
            }
        return {
            "ok": True,
            "project": project,
            "view": view,
            **ledger_module.summary(project, root=checkout_path),
        }
    except (
        ledger_module.LedgerError,
        crew_module.CrewError,
        flight_module.FlightConfigError,
        RunQueryError,
    ) as exc:
        return {
            "ok": False,
            "error": "crew_error",
            "project": project,
            "detail": str(exc),
        }
