"""The durable half of a run: a committed ledger owned by the repository.

Run state has two natures that must not share a home. While a worker is in
flight its record changes every few seconds and is worthless once the run ends,
so it lives in a pointer under reckon's config home that is never committed.
Once the run completes, the record is durable evidence of how a plan was
implemented — and plans are repo-local and committed, so their implementation
record is too.

The state directory ``<config-home>/state/<project>`` is a symlink into
``<repo>/docs/state/<project>``. Each completed run owns a file under ``runs/``;
exclusive creation keeps concurrent promotions independent and refuses a
duplicate without rewriting history. Roster and hold edits use version-paired
transactions in the run store, independently of the committed aggregate.

Two rules shape everything here.

**Nothing transient is committed, and nothing durable is only cached.** The
ledger holds the roster, completed runs and budget holds; it never holds a pid,
a worktree path or a phase. Holds sit beside runs because they have no worker,
worktree, commit or gate, and therefore must not enter worker-effort
measurements. :func:`append_run` refuses a second record for a run id
because a double promotion double-counts the very measurements
the calibration readers consume.

**A measurement is only falsifiable if it is captured at the moment it is
knowable.** Wall-clock, the agent configuration that ran the node, the scoped
diff and whether the scope was widened mid-flight cannot be reconstructed after
the worktree is gone, so they are fields of the record rather than something a
later reader derives. A scope-changed run measures neither the estimate nor the
worker, so :func:`effort_report` excludes it and says how many it excluded
rather than averaging it in silently.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Reached through the module rather than by importing its names: a reload
# rebinds the store's classes in place, and a captured exception class would
# then no longer match the one its own function raises.
from reckon import _store, file_memo
from reckon._plan_html import SECTION_NUMBER_PATTERN
from reckon._timestamps import parse_utc
from reckon.git_head import _common_git_directory, _git_directory
from reckon.node_exclusive_lock import exclusive_lock

_LOG = logging.getLogger(__name__)
_DAMAGED_RUN_RECORDS: ContextVar[tuple[str, tuple[Path, ...]]] = ContextVar(
    "ledger_damaged_run_records", default=("", ())
)


def damaged_run_records(project: str) -> tuple[Path, ...]:
    """Return damaged documents found by this context's latest project read."""
    recorded_project, paths = _DAMAGED_RUN_RECORDS.get()
    return paths if recorded_project == project else ()


def _report_damaged_run_records(project: str, paths: Iterable[Path]) -> None:
    damaged = tuple(sorted(set(paths)))
    _DAMAGED_RUN_RECORDS.set((project, damaged))
    for path in damaged:
        _LOG.warning("skipping damaged run record at %s", path)


# The slug the ledger occupies in a project's state directory. It sits beside
# index.json rather than inside it because project config and implementation
# history have different write cadences and different readers.
LEDGER_SLUG = "crew"

# A gate verdict is one of three so the field stays machine-readable for the
# calibration loops that read it. "not-run" is a real answer: a gate whose
# evidence could not be produced is a recorded negative, not a silent pass.
GATE_VERDICTS = ("passed", "failed", "not-run")

#: The suite-delta outcomes the rollup tallies. The first four are what a
#: promotion measures against its arms; ``not-run`` is what a hand-merged run
#: records, because the branch already carries its change and there is no pair
#: of arms left to compare; ``not-measured`` is what a delivery that changes
#: none of the measured inputs records, because the pair could only run one
#: suite twice over an unchanged product. Each counts under its own key so such
#: a row stays visible in the rollup rather than dropping out of it.
SUITE_DELTA_OUTCOMES = (
    "clean",
    "refused",
    "waived",
    "unchanged",
    "not-run",
    "not-measured",
)

# Substitutions attributable only to the backend swap a shadow exists to
# measure. Any other key in a lineage's "substituted" map means something
# besides the candidate backend changed, which confounds the comparison.
_SHADOW_BACKEND_ONLY_KEYS = frozenset({"backend", "launch", "model"})

FAILURE_CLASSIFICATIONS = (
    "work-rejected",
    "correct-refusal",
    "malformed-node",
    "infrastructure-failure",
    "pre-existing-failure",
    "negative-result",
)

USABLE_COMPLETION_SOURCES = frozenset({"terminal_event", "stream_mtime", "provided"})

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_MAX_RETRY_DELAY_SECONDS = 0.05

# Backends launched against hardware this operation owns outright rather than
# a metered API. The harness still emits a total_cost_usd figure computed for
# whatever model name it was told to speak, but no per-token price was ever
# charged for it, so recording that figure as spend inverts any comparison
# that ranks lanes by cost — the free lane reads as the dearest one. See
# flight.yaml's local_backend documentation for the concrete host mapping.
UNMETERED_BACKENDS = frozenset({"clive", "clive-glm"})

# The suffix that marks a catalogue-declared budget group as billed a flat
# subscription rather than metered per token. The flight schema fixes no
# separate billing key, so the group name carries it: the catalogue declares
# ``claude-sub`` and ``codex-sub`` on the backends that draw on them, and a
# group whose name carries this suffix is subscription-billed, so its lanes'
# harness cost is not spend.
SUBSCRIPTION_GROUP_SUFFIX = "-sub"

# Declared schema for completed ledger rows; tests ensure every key a promoted row
# writes is declared here before merging new measurements.
RECORD_FIELDS = (
    "run_id",
    "plan",
    "section",
    "node",
    "node_definition",
    "role",
    "spec_level",
    "execution_fit",
    "attempt_kind",
    "attempt",
    "member",
    "backend",
    # The lane and model key the backend serves, resolved through the catalogue's
    # one name resolver and written beside ``backend`` so a row stays attributable
    # after a backend name retires. Null when the name resolves to no pair.
    "lane",
    "model_key",
    "local",
    # The width the request was dispatched at: "plan" for a whole-plan call,
    # "batch" for a batch file, "section" for a call naming one section. Null on
    # a row whose request recorded no width.
    "dispatch_width",
    "agent",
    "dispatched_at",
    "completed_at",
    "completed_at_source",
    "wall_seconds",
    "duration_measurement",
    "worker_seconds",
    "worker_seconds_source",
    "stalled",
    "time_budget",
    "base_sha",
    "commits",
    "no_commit",
    "commit_resolution",
    "changed_lines",
    "tests_added",
    "gate",
    "gate_check",
    "suite_delta",
    "failure_classification",
    "outcome",
    # The verb a coordinator recorded for why this run's pointer outlived its
    # session, carried onto the committed row because promotion deletes the
    # pointer, which is the only other copy. Null on a row whose run carried no
    # disposition, so a reader can tell a run that was disposed of deliberately
    # from one whose field was never written.
    "disposition",
    "worktree_retention",
    "manifest_path",
    "scope_changed",
    "scope_acceptances",
    # The crew session that dispatched the run, distinct from ``session_id``
    # (the worker's own harness session).
    "session",
    "session_id",
    "session_harness",
    "session_model",
    "budget",
    "lane_receipt",
    "lineage",
    "shadow_controlled",
    "shadow_patch",
    "boundary_waiver",
    "domain_waiver",
    "resume_waiver",
    "watch_override",
    "review",
    # The reviewed run's answers: what a repair dispatched against this row
    # declared it acted on or declined, each entry naming the finding's id, the
    # action, and either the commit that answered it or the reason it was left
    # alone. Null on a row no repair has answered, so a reader can tell a row
    # with no answers from one whose answers were never recorded.
    "findings_answered",
    "clone_matches",
    "review_tier",
    # What promoted the run: "review-acceptance" when a clean stored review
    # accepted it without a coordinator, "review-self" when a review run
    # promoted itself once its stored record parsed, null on every row a
    # coordinator promoted. Always present so a reader can tell an
    # autonomously promoted row is distinguishable from one whose value was
    # never written.
    "promoted_by",
    "picker_selection",
    "route_mode",
    "unreconciled_override",
    "orchestrator_lane_override",
    # A brief run's authority in place of a plan section: the digest and stored
    # path of the brief it read, the plan an unplanned implement landing changed,
    # and the reason it changed none. All three ride every row, null when the run
    # needed neither, so a reader can tell an unrecorded value from one never
    # asked for.
    "brief",
    "plan_link",
    "unplanned_reason",
)


class LedgerError(Exception):
    """A ledger read or write cannot proceed, and the message says why."""


class DamagedRunRecordError(LedgerError):
    """A run document exists but cannot represent its named run."""


class SuiteDeltaError(LedgerError):
    """An armed promotion lacks evidence or adds suite failures."""

    def __init__(
        self,
        detail: str,
        *,
        missing_fields: Iterable[str] = (),
        added_failure_ids: Iterable[str] = (),
    ) -> None:
        self.missing_fields = [str(field) for field in missing_fields]
        self.added_failure_ids = sorted(
            {str(test_id) for test_id in added_failure_ids if str(test_id).strip()}
        )
        super().__init__(detail)


_TRAILING_VERSION = re.compile(r"^[-._]v?\d+(?:[._-]\d+)*$")


def _declared_version(model_id: str, stem: str) -> tuple[int, ...] | None:
    """The version a declared model id appends to ``stem``, or ``None``.

    A model id carries a version when what follows ``stem`` is a separator and
    then nothing but numbers, such as ``-5-5`` or ``-4-5-20251001``. An id that
    puts its version in the middle (``acme-6.1-sol``) or ends in a name
    (``acme-v4.1-flash``) declares no trailing version, so it never answers
    a versionless name: the numbers there identify the model, not a release of
    it.
    """
    if model_id == stem or not model_id.startswith(stem):
        return None
    rest = model_id[len(stem) :]
    if not _TRAILING_VERSION.match(rest):
        return None
    parts = rest.lstrip("-_.").lstrip("v").replace(".", "-").replace("_", "-")
    return tuple(int(part) for part in parts.split("-"))


def _latest_version_matches(
    name: str, lanes: Mapping[str, Any]
) -> set[tuple[str, str]]:
    """Resolve a versionless model name to the newest declared version.

    ``acme-large`` names the same model family as ``acme-large-5-5``, and
    ``acme-large-5`` names a major version of it; both resolve to the highest
    version the catalogue implements, so promoting a model to a new release
    needs no alias edit. Only entries at the newest version stay candidates, so
    a versionless name never resolves to a superseded release. Exact keys, ids
    and aliases are matched before this runs and never reach it.
    """
    best: dict[tuple[str, str], tuple[int, ...]] = {}
    for lane_name, declaration in lanes.items():
        if not isinstance(declaration, Mapping):
            continue
        for key, settings in (declaration.get("models") or {}).items():
            if not isinstance(settings, Mapping):
                continue
            version = _declared_version(str(settings.get("model") or ""), name)
            if version is None:
                continue
            pair = (str(lane_name), str(key))
            if pair not in best or version > best[pair]:
                best[pair] = version
    if not best:
        return set()
    newest = max(best.values())
    return {pair for pair, version in best.items() if version == newest}


def resolve_name(
    name: str, *, lane: str | None = None
) -> tuple[str | None, str | None]:
    """Resolve a catalogue lane, model key, model id or alias to one pair.

    Undeclared names stay unknown. A bare model shared by lanes is refused;
    callers reading a record that already names a lane can constrain the match.
    Historical aliases remain valid even when their model is no longer offered.
    A model named without its version resolves to the newest version the lane
    declares, which is what keeps a caller on the current release while the
    catalogue moves it forward.
    """
    from reckon import flight

    name = str(name or "").strip()
    if not name:
        return None, None
    path = flight.model_catalogue_path()
    catalogue = flight.read_layer_file(path)
    lanes = catalogue.get("lanes") or {}
    aliases = catalogue.get("aliases") or {}
    matches: set[tuple[str, str]] = set()
    if name in aliases:
        entry = aliases[name]
        matches.add((entry["lane"], entry["model_key"]))
    elif name in lanes:
        matches.add((name, lanes[name]["default_model"]))
    else:
        for lane_name, declaration in lanes.items():
            for key, settings in (declaration.get("models") or {}).items():
                if name in (key, settings.get("model"), settings.get("alias")):
                    matches.add((lane_name, key))
        for entry in aliases.values():
            if name == entry["model_key"]:
                matches.add((entry["lane"], entry["model_key"]))
        if not matches:
            matches = _latest_version_matches(name, lanes)
    if lane:
        matches = {pair for pair in matches if pair[0] == lane}
    if len(matches) > 1:
        raise ValueError(
            f"ambiguous routing name {name!r}; declared by lanes "
            + ", ".join(sorted(pair[0] for pair in matches))
        )
    return next(iter(matches), (None, None))


def lanes_declaring_model(model: str) -> list[str]:
    """Every catalogue lane that declares ``model`` as a key, id or alias.

    A bare name a single lane declares resolves directly; a name two lanes
    declare makes :func:`resolve_name` raise, so each lane is asked in turn.
    Used to name the declaring lane(s) when a model is refused for being
    outside the lane it was asked for.
    """
    from reckon import flight

    catalogue = flight.read_layer_file(str(flight.model_catalogue_path()))
    declaring: list[str] = []
    for lane_name in catalogue.get("lanes") or {}:
        try:
            match_lane, _key = resolve_name(model, lane=str(lane_name))
        except ValueError:
            continue
        if match_lane is not None:
            declaring.append(str(lane_name))
    return declaring


def _undeclared_model_refusal(model: str, lane: str | None) -> str:
    """The one message both ``--model`` and a picker route refuse a name with.

    A lane was named and the model is declared elsewhere: the refusal names the
    model, the lane it was asked for and the lane that declares it. No lane was
    named: the message names only the model. Either way the same pair produces
    the same text whichever route reached the resolver.
    """
    if lane is not None:
        declaring = [name for name in lanes_declaring_model(model) if name != lane]
        if declaring:
            label = "lane" if len(declaring) == 1 else "lanes"
            names = ", ".join(repr(name) for name in sorted(declaring))
            return (
                f"model {model!r} is declared by {label} {names}, "
                f"not by the {lane!r} lane it was asked for"
            )
        return (
            f"model {model!r} is not declared by the {lane!r} lane it was "
            "asked for, and names no model, model id or alias the catalogue "
            "declares"
        )
    return f"{model!r} names no model, model id or alias the catalogue declares"


def backend_serving_model(
    config: Mapping[str, Any], *, lane: str | None, model: str
) -> tuple[str, str, str]:
    """Resolve a lane and a model name to the configured backend that serves it.

    The pair comes from :func:`resolve_name` over the model catalogue, so a
    model key, a model id and an alias all reach the same ``(lane, model_key)``
    and the configured backend whose entry carries that pair is returned with
    it. A lane's own backend serves its other declared models when no separate
    entry carries the pair. A name no lane declares, a lane that does not
    declare the name and a pair no configured backend serves are refused, so
    ``--model`` and a picker route refuse an undeclared pair identically rather
    than each spelling its own. Returns ``(backend_name, lane, model_key)``.
    """
    resolved_lane, key = resolve_name(model, lane=lane)
    if resolved_lane is None:
        raise ValueError(_undeclared_model_refusal(model, lane))
    for name, entry in (config.get("backends") or {}).items():
        if not isinstance(entry, Mapping):
            continue
        if (
            str(entry.get("lane")) == resolved_lane
            and str(entry.get("model_key")) == key
        ):
            return str(name), resolved_lane, key
    declared_lane = (config.get("lanes") or {}).get(resolved_lane) or {}
    lane_backend = (config.get("backends") or {}).get(resolved_lane)
    if (
        isinstance(declared_lane, Mapping)
        and key in (declared_lane.get("models") or {})
        and isinstance(lane_backend, Mapping)
        and lane_backend.get("lane") == resolved_lane
    ):
        return resolved_lane, resolved_lane, key
    raise ValueError(
        f"model {model!r} resolves to lane {resolved_lane!r} model key {key!r}, "
        "which no configured backend serves"
    )


def normalize_identity(
    record: Mapping[str, Any], *, lane: str | None = None
) -> dict[str, Any]:
    """Add read-time identity fields without changing stored name vocabulary.

    A recorded pair is authoritative. An explicitly recorded model narrows the
    backend's lane; an unknown model never inherits today's lane default.
    Agent and reviewer blocks carry the same identity alongside their raw fields.
    """
    result = dict(record)
    source = next(
        (
            record[key]
            for key in ("agent", "reviewer")
            if isinstance(record.get(key), Mapping)
        ),
        {},
    )
    name = str(
        record.get("backend") or source.get("backend") or record.get("lane") or ""
    )
    lane = record.get("lane") or lane or source.get("lane")
    key = record.get("model_key")
    resolved_lane, resolved_key = resolve_name(name, lane=lane)
    lane = lane or resolved_lane
    model = key or record.get("model") or source.get("model_key") or source.get("model")
    if not model and not name:
        model = record.get("alias") or source.get("alias")
    if not (lane and key):
        if model:
            model_lane, key = resolve_name(str(model), lane=lane)
            # A model-specific name preserves its historical key even when
            # the recorded model id has retired from the catalogue.
            if key is None and name != resolved_lane:
                key = resolved_key
            lane = lane or model_lane
        else:
            key = resolved_key
    if lane:
        result.update(lane=lane, model_key=key)
    for nested in ("agent", "reviewer", "review"):
        if isinstance(record.get(nested), Mapping):
            result[nested] = normalize_identity(
                record[nested], lane=lane if nested == "agent" else None
            )
    return result


def normalize_section(value: Any) -> str:
    """Return the canonical spelling for a numbered plan section."""
    section = re.sub(r"\s+", " ", str(value or "").strip())
    match = re.fullmatch(
        rf"(?:§\s*|#?s(?:ection)?\s*)?({SECTION_NUMBER_PATTERN})",
        section,
        re.IGNORECASE,
    )
    return f"§{match.group(1)}" if match else section


def shadow_controlled(lineage: Any, *, contaminated: Any = None) -> bool:
    """Return whether a shadow's recorded lineage reproduced its primary's configuration.

    The sole definition of the control predicate: read ``lineage.configuration``
    (written once, at shadow dispatch, by comparing the resolved primary and
    shadow agent settings) and check that every key it marks "substituted" is
    the candidate backend, its launch mode, or its model — the differences a
    backend swap necessarily produces. A substituted effort, sandbox, or time
    budget means the pair also varied on a dimension the shadow ladder is not
    measuring, so the comparison is confounded. Lineage carrying no recorded
    configuration cannot be verified either way and is not controlled.

    A row whose stream read the primary's landed answer or its records is not
    controlled whatever the configuration: a matched configuration compares
    nothing when the shadow copied the answer instead of deriving it.
    ``contaminated`` carries that verdict (the run row's ``shadow_contaminated``,
    written by promotion's scan) and makes the pair uncontrolled whenever it
    holds a reason.
    """
    if contaminated:
        return False
    if not isinstance(lineage, Mapping) or lineage.get("kind") != "shadow":
        return False
    configuration = lineage.get("configuration")
    if not isinstance(configuration, Mapping):
        return False
    substituted = configuration.get("substituted")
    if not isinstance(substituted, Mapping) or not substituted:
        return False
    return all(str(key) in _SHADOW_BACKEND_ONLY_KEYS for key in substituted)


def gate_check_missing_fields(gate_check: Any) -> list[str]:
    """Name which required fields a gate-check mapping is missing, if any."""
    check = gate_check if isinstance(gate_check, Mapping) else {}
    missing: list[str] = []
    if not str(check.get("command") or "").strip():
        missing.append("command")
    exit_status = check.get("exit_status")
    if (
        exit_status is None
        or isinstance(exit_status, bool)
        or not isinstance(exit_status, int)
    ):
        missing.append("exit_status")
    if (
        not str(check.get("log_path") or "").strip()
        and not str(check.get("log_digest") or "").strip()
    ):
        missing.append("log path or digest")
    return missing


def _normalized_gate_check(gate_check: Any) -> dict[str, Any] | None:
    """Return the stored shape of a gate check, or None when nothing was given."""
    if not isinstance(gate_check, Mapping):
        return None
    command = str(gate_check.get("command") or "").strip()
    exit_status = gate_check.get("exit_status")
    log_path = str(gate_check.get("log_path") or "").strip()
    log_digest = str(gate_check.get("log_digest") or "").strip()
    if not command and exit_status is None and not log_path and not log_digest:
        return None
    return {
        "command": command,
        "exit_status": exit_status,
        "log_path": log_path or None,
        "log_digest": log_digest or None,
    }


def suite_observation_missing_fields(
    observation: Any,
    *,
    name: str,
) -> list[str]:
    """Name absent evidence in one parsed suite observation."""
    if not isinstance(observation, Mapping):
        return [name]
    missing: list[str] = []
    missing.extend(
        f"{name}.{field}"
        for field in ("revision", "command")
        if not str(observation.get(field) or "").strip()
    )
    exit_status = observation.get("exit_status")
    if isinstance(exit_status, bool) or not isinstance(exit_status, int):
        missing.append(f"{name}.exit_status")
    if observation.get("completed") is not True:
        missing.append(f"{name}.completed")
    failure_count = observation.get("failure_count")
    failure_ids = observation.get("failure_ids")
    if (
        isinstance(failure_count, bool)
        or not isinstance(failure_count, int)
        or failure_count < 0
    ):
        missing.append(f"{name}.failure_count")
    if not isinstance(failure_ids, list) or any(
        not isinstance(test_id, str) or not test_id.strip() for test_id in failure_ids
    ):
        missing.append(f"{name}.failure_ids")
    elif isinstance(failure_count, int) and failure_count != len(failure_ids):
        missing.append(f"{name}.failure_count_matches_failure_ids")
    if (
        not str(observation.get("log_path") or "").strip()
        and not str(observation.get("log_digest") or "").strip()
    ):
        missing.append(f"{name}.log_path_or_log_digest")
    return missing


def suite_observation_is_uncounted(observation: Any) -> bool:
    """Whether an arm never reached a count.

    An arm whose program aborted before pytest printed its summary, or whose
    summary carried no count, states exactly what it observed: no failure
    count exists for an arm that never reached a summary, so ``completed`` is
    false or the count is not a number. Such an arm is unmeasured rather than
    malformed — it is the shape a gated run records when its suite cannot run
    on the CPU it was armed for — and the difference from a measured zero is
    the point.
    """
    if not isinstance(observation, Mapping):
        return False
    if observation.get("completed") is not True:
        return True
    failure_count = observation.get("failure_count")
    return isinstance(failure_count, bool) or not isinstance(failure_count, int)


def normalized_suite_observation(
    observation: Mapping[str, Any],
    *,
    unmeasured_reason: str = "",
) -> dict[str, Any]:
    """Return the stable ledger shape of a validated suite observation.

    An arm that never reached a count is recorded as unmeasured instead of
    raising: its count is null, ``unmeasured`` is true, and the reason the
    caller was given travels with it. A completion that waived its suite pair
    for exactly this reason therefore lands, and the row says the arm measured
    no count rather than that the arm passed.
    """
    shared = {
        "revision": str(observation.get("revision") or "").strip(),
        "command": str(observation.get("command") or "").strip(),
        "log_path": str(observation.get("log_path") or "").strip() or None,
        "log_digest": str(observation.get("log_digest") or "").strip() or None,
        "failure_ids": sorted(
            {str(item).strip() for item in observation.get("failure_ids") or ()}
        ),
    }
    if suite_observation_is_uncounted(observation):
        exit_status = observation.get("exit_status")
        return {
            "revision": shared["revision"],
            "command": shared["command"],
            "exit_status": (
                int(exit_status)
                if isinstance(exit_status, int) and not isinstance(exit_status, bool)
                else None
            ),
            "log_path": shared["log_path"],
            "log_digest": shared["log_digest"],
            "completed": False,
            "failure_count": None,
            "failure_ids": shared["failure_ids"],
            "unmeasured": True,
            "unmeasured_reason": str(unmeasured_reason).strip() or None,
        }
    return {
        "revision": shared["revision"],
        "command": shared["command"],
        "exit_status": int(observation["exit_status"]),
        "log_path": shared["log_path"],
        "log_digest": shared["log_digest"],
        "completed": True,
        "failure_count": int(observation["failure_count"]),
        "failure_ids": shared["failure_ids"],
    }


def added_failure_ids(
    baseline: Mapping[str, Any] | None, after: Mapping[str, Any] | None
) -> list[str]:
    """Return failure ids present in ``after`` but absent from ``baseline``.

    The shared coverage rule accepts a bare baseline name for a qualified head
    id while keeping qualified ids from different files distinct. Per-failure
    attribution uses the same identities as the suite-delta promotion gate.
    """
    from reckon.crew.review import failure_ids_covered

    baseline_ids = (
        set(baseline.get("failure_ids") or [])
        if isinstance(baseline, Mapping)
        else set()
    )
    after_ids = (
        set(after.get("failure_ids") or []) if isinstance(after, Mapping) else set()
    )
    return sorted(failure_ids_covered(baseline_ids, after_ids))


def inherited_failure_ids(
    covering: Mapping[str, Any] | None,
    head_ids: Iterable[str],
    revision: str,
) -> dict[str, str]:
    """Attribute each head failure the covering arm also shows.

    A head failure that the covering arm — the primary-branch head a promotion
    or landing is compared against — already shows is that branch's own. The
    promotion gate and the landing measure both report it with the revision
    that carries it instead of charging it to the delivery. One coverage rule
    serves both, so the two callers cannot disagree about which id was
    inherited.
    """
    from reckon.crew.review import failure_ids_covered

    distinct = list(dict.fromkeys(head_ids))
    covering_ids = (
        set(covering.get("failure_ids") or [])
        if isinstance(covering, Mapping)
        else set()
    )
    uncovered = failure_ids_covered(covering_ids, distinct)
    return {
        failure_id: revision for failure_id in distinct if failure_id not in uncovered
    }


def failure_attribution_missing_fields(
    attribution: Any,
    after: Mapping[str, Any] | None,
    *,
    name: str = "failure_attribution",
) -> list[str]:
    """Name attribution entries that cannot be trusted as evidence.

    An attributed failure id absent from the after observation cannot be a
    real failure the worker saw, and an entry with no candidate commit is
    prose rather than an attribution.
    """
    from reckon.crew.review import failure_ids_covered

    if attribution is None:
        return []
    if not isinstance(attribution, Mapping):
        return [name]
    after_ids = (
        set(after.get("failure_ids") or []) if isinstance(after, Mapping) else set()
    )
    missing: list[str] = []
    for failure_id, commit in attribution.items():
        label = f"{name}[{failure_id}]"
        if not after_ids or failure_ids_covered({failure_id}, after_ids) == after_ids:
            missing.append(f"{label} not in after_suite.failure_ids")
        elif not str(commit or "").strip():
            missing.append(f"{label} has no candidate commit")
    return missing


def new_failure_attribution(
    baseline: Mapping[str, Any] | None,
    after: Mapping[str, Any] | None,
    attribution: Mapping[str, Any] | None,
) -> dict[str, str]:
    """Return each newly added failure's candidate commit.

    "New" is exactly :func:`added_failure_ids` — an entry naming a
    pre-existing failure (one also present in ``baseline``) is dropped rather
    than treated as an attribution, so a worker cannot attribute a failure it
    did not introduce.
    """
    from reckon.crew.review import failure_ids_covered

    added = set(added_failure_ids(baseline, after))
    mapping = attribution if isinstance(attribution, Mapping) else {}
    result: dict[str, str] = {}
    # Keep the measured head spelling as the key, so callers can account for
    # every added id even when the attribution names it bare.
    for failure_id, commit in mapping.items():
        if str(commit or "").strip():
            for covered in added - failure_ids_covered({failure_id}, added):
                result[covered] = str(commit).strip()
    return result


# ── Routing evidence (recorded at promotion) ────────────────────────────────
#
# A routing measure that only read the worker manifest decays as run
# directories are cleaned, and a later touch of paths the earlier manifest
# already named is a different event from a touch of paths it never did — yet
# both read alike on a ledger row carrying only a manifest path and free-text
# outcome. The three facts below are therefore captured onto each promoted row
# at the moment the evidence exists, so a later measure does not need the file
# that produced them.


def _path_like_tokens(text: str) -> list[str]:
    """Return the repository-path-shaped words inside one prose entry.

    An outside-scope entry is free text a worker wrote, so a path it names may be bare
    (``reckon/crew/promotion.py``) or embedded in prose (``"workers.py is
    outside the fence"``). A token counts as a path when it carries a slash or
    ends in a file suffix — and is excluded when it is an option (``--flag``)
    or a bare word. The host is a POSIX checkout, so the slash rule is enough
    for repository-relative paths, which is the frame the later row's changed
    paths are recorded in.
    """
    tokens: list[str] = []
    for token in re.split(r"[\s,]+", text):
        candidate = token.strip().strip("\"'`()[]{}*<>")
        if not candidate or candidate.startswith("-") or "://" in candidate:
            continue
        if "/" in candidate or re.fullmatch(r"[\w./-]+\.[A-Za-z0-9]{1,8}", candidate):
            tokens.append(candidate)
    return tokens


def outside_scope_paths_from_entries(entries: Any) -> list[str]:
    """Extract the repository paths a manifest's ``outside_scope`` names.

    A following run touching the paths an earlier manifest already named is the
    continuation of that node's stated followup — a different routing event
    from touching paths it never named. The extraction treats the source as
    the prose it is: a structured entry may be a mapping with its own ``path``
    or ``paths`` keys, and a textual entry is split into path-shaped tokens.
    Paths keep first-appearance order and duplicates are dropped, so the list
    stays comparable against a later row's ``changed_lines`` paths.
    """
    paths: list[str] = []
    seen: set[str] = set()
    for entry in entries or ():
        candidates: list[str]
        if isinstance(entry, Mapping):
            candidates = [str(entry["path"])] if entry.get("path") else []
            nested_paths = entry.get("paths")
            if isinstance(nested_paths, str):
                candidates.extend(_path_like_tokens(nested_paths))
            elif isinstance(nested_paths, list):
                for nested in nested_paths:
                    if isinstance(nested, Mapping):
                        if str(nested.get("path") or "").strip():
                            candidates.append(str(nested["path"]).strip())
                    elif str(nested or "").strip():
                        candidates.extend(_path_like_tokens(str(nested)))
        else:
            candidates = _path_like_tokens(str(entry))
        for candidate in candidates:
            cleaned = str(candidate).strip()
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            paths.append(cleaned)
    return paths


def _run_tip(record: Mapping[str, Any]) -> str:
    """Return the last cited commit of a promoted run, or empty."""
    commits = record.get("commits")
    if isinstance(commits, list):
        for commit in reversed(commits):
            if str(commit or "").strip():
                return str(commit).strip()
    return ""


def predecessor_run_id(
    *,
    supplied: Any,
    base_sha: str,
    runs: Iterable[Mapping[str, Any]] | None,
    exclude_run_id: str = "",
) -> str | None:
    """Return the run id this run continues, or None when none is evident.

    A coordinator-supplied value is authoritative when present — it names a
    predecessor the dispatcher already knows. Otherwise the link is derived
    from the repository: a run whose base commit is the promoted tip of exactly
    one earlier run is that run's continuation. A base matching several runs,
    or no run, names no predecessor, and the caller omits the field rather
    than writing null — a run without a predecessor must not read like one
    whose linkage was measured and found empty.
    """
    supplied_run = str(supplied or "").strip()
    if supplied_run:
        return supplied_run
    base = str(base_sha or "").strip()
    if not base:
        return None
    matches = {
        str(item.get("run_id") or "")
        for item in runs or ()
        if str(item.get("run_id") or "")
        and str(item.get("run_id") or "") != exclude_run_id
        and _run_tip(item) == base
    }
    if len(matches) == 1:
        return matches.pop()
    return None


# A correction signal is phrasing a worker uses to state that a factual premise
# of its brief is wrong. The list is the vocabulary, and it is deliberately
# small so a normal report almost never trips it; the count is of statements,
# not of marker hits, so a correction spanning words stays one correction.
_CORRECTION_SIGNAL = re.compile(
    r"disput(?:e|es|ed|ing) +the +(?:premise|brief|spec)"
    r"|contrary to the (?:brief|spec|brief's premise)"
    r"|contradicts the (?:brief|spec)"
    r"|the (?:stated )?premise .{0,60}?(?:is|was) +(?:incorrect|wrong|false|"
    r"untrue|not the case|no longer (?:true|the case))",
    re.IGNORECASE,
)


def stated_correction_count(report_text: Any) -> int | str:
    """Count corrections the worker's report states against the brief's premises.

    The worker's own report is the only evidence that a premise was corrected,
    so the count comes from the report text — never from a later reader's
    opinion of the work. A report that can be read is scanned and the number of
    distinct statements carrying a correction signal is returned, zero when the
    worker made none. A report that cannot be read returns the string
    ``"unknown"``, because a measured zero and an unmeasured report are
    different values and merging them is what makes a dispute invisible.
    """
    text = str(report_text or "")
    if not text.strip():
        return "unknown"
    from reckon.crew.reports import parse_manifest

    try:
        manifest = parse_manifest(text)
    except (KeyError, ValueError):
        return "unknown"
    structured = manifest.get("premise_corrections")
    if structured is not None:
        if isinstance(structured, list):
            items = structured
        else:
            items = [
                part.strip()
                for part in re.split(r"[\n,]+", str(structured))
                if part.strip()
            ]
        return sum(1 for item in items if str(item or "").strip())
    return sum(1 for line in text.splitlines() if _CORRECTION_SIGNAL.search(line))


def evidence_records_for_plan(
    project: str,
    plan: str,
    root: str | Path | None = None,
) -> list[Path]:
    """Return typed evidence resources whose back-link names ``plan``.

    Both live evidence and frozen evidence are authoritative at closure. A
    project-qualified reference only matches when its qualifier names the
    project being written.
    """
    from reckon import _plan_html
    from reckon._schema import parse_plan_ref

    docs_dir = _store._docs_dir_for_project(project, root)
    if docs_dir is None:
        return []
    evidence_dir = docs_dir / "evidence"
    candidates = [
        *evidence_dir.glob("*.html"),
        *evidence_dir.glob("archive/*.html"),
    ]
    matches: list[Path] = []
    for path in sorted(candidates):
        record = _plan_html.parse_plan(path)
        if record.get("type") != "evidence":
            continue
        for raw_ref in record.get("evidence_for") or []:
            ref = parse_plan_ref(raw_ref)
            if ref is not None and not ref.is_external(project) and ref.slug == plan:
                matches.append(path)
                break
    return matches


def _utc_now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _retry_backoff(attempt: int) -> None:
    """Yield to competing ledger writers with a small jittered delay."""
    ceiling = min(_MAX_RETRY_DELAY_SECONDS, 0.002 * (2**attempt))
    time.sleep(random.uniform(ceiling / 2, ceiling))  # noqa: S311 - scheduling jitter


# ── Location and raw access ─────────────────────────────────────────────────


def ledger_path(project: str, root: str | Path | None = None) -> Path:
    """Return the ledger file for a project.

    Without ``root`` this resolves through the config-home state directory,
    which is symlinked into the registered checkout — the same route
    ``index.json`` takes. With ``root`` (a checkout's repo root) it resolves
    under that checkout, which is what lets a worker inside a worktree read and
    write its own ledger instead of the registered main one.
    """
    if not _SAFE_ID.fullmatch(str(project)):
        raise LedgerError(f"project {project!r} must match {_SAFE_ID.pattern}")
    return _store.state_path(project, LEDGER_SLUG, root)


def _run_ledger_root(project: str, root: str | Path | None) -> Path | None:
    """Resolve the checkout that owns a promoted run's project.

    A run may implement one project's plan in a different repository. Its
    pointer therefore names the code checkout, which is not necessarily where
    the project's durable state belongs. A checkout proves local ownership by
    carrying that project's index; otherwise the mount registry is the
    authority. Missing registry data fails closed once a registry exists,
    rather than creating another project's state beneath the code checkout.
    """
    if root is None:
        return None
    requested = Path(root).expanduser().resolve()
    local_index = _store.state_path(project, "index", requested)
    if local_index.is_file():
        return requested

    mounts_path = _store._mounts_path()
    if not mounts_path.is_file():
        return requested

    from reckon import flight

    try:
        mounted_docs = flight.mounted_project_docs().get(project)
    except flight.FlightConfigError as exc:
        raise LedgerError(
            f"cannot resolve the ledger checkout for project {project!r}: "
            f"the promoting checkout is {requested}, and mount registry "
            f"{mounts_path} is unreadable: {exc}"
        ) from exc
    if mounted_docs is not None and mounted_docs.is_dir():
        return mounted_docs.parent.resolve()

    requested_ledger = ledger_path(project, requested)
    raise LedgerError(
        f"cannot resolve the ledger checkout for project {project!r}: "
        f"the promoting checkout would write {requested_ledger}, but mount "
        f"registry {mounts_path} names no readable checkout for that project"
    )


def serialize_run(record: Mapping[str, Any]) -> str:
    """Encode a complete run identically for comparison, export and promotion."""
    return json.dumps(dict(record), sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def run_path(project: str, run_id: str, root: str | Path | None = None) -> Path:
    """Resolve a run beside the project's aggregate ledger."""
    if not _SAFE_ID.fullmatch(str(run_id)):
        raise LedgerError(f"run id {run_id!r} must match {_SAFE_ID.pattern}")
    return ledger_path(project, root).parent / "runs" / f"{run_id}.json"


def write_run_file(
    project: str,
    row: Mapping[str, Any],
    root: str | Path | None = None,
    *,
    fsync: bool = True,
    mode: int | None = 0o600,
) -> Path:
    """Persist one run where it is held: its own file under ``runs/``.

    The record goes through :func:`serialize_run`, the one encoder for a run, so
    the file cannot drift from a copy of the same row the aggregate holds, which
    :func:`load` refuses to read as the same history. Every writer that amends a
    row that owns a file calls this rather than encoding the row itself.

    ``mode`` is the permission bits the file must carry. A caller amending a
    file it did not create passes ``None``, leaving the bits the file already
    has, which is what a rewrite that only re-encodes an existing row wants.

    The store holds the same row, and it is the copy a stored read answers
    from, so an amendment reaches it here too: a row rewritten in its file and
    left stale in the store would be read as the revision it superseded by
    every reader that does not walk the documents.
    """
    target = run_path(project, str(row["run_id"]), root)
    _store.write_atomically(
        target,
        lambda handle: handle.write(serialize_run(row)),
        mode=mode,
        fsync=fsync,
    )
    _sync_amended_run(project, row)
    from reckon.crew import open_run_index

    _bump_generation(project)
    open_run_index.record_written(project, row, root)
    _index_record_written_document(project, root, row, target)
    return target


def _sync_amended_run(project: str, row: Mapping[str, Any]) -> None:
    """Bring the store's copy of an amended run row up to date, or refuse.

    A store that does not hold the run is left alone — a project with no store
    does not acquire one from an amendment — so the ordinary write of a row
    nothing has promoted costs one existence check and no store write.

    A store that declines the amendment is a refusal rather than an unhealthy
    index: the store is the durable authority, and a row amended in its file
    while the store keeps the revision it superseded is exactly the history a
    stored read would answer with. The file has already been rewritten when
    this runs, so the refusal names the repair. A caller that must leave
    neither copy ahead of the other passes the row it read, and a rerun after
    the repair converges.
    """
    from reckon import run_store

    try:
        run_store.sync(project, dict(row))
    except Exception as exc:  # every store failure is a refusal
        raise LedgerError(
            f"cannot record the amendment to run {str(row.get('run_id'))!r} in "
            f"the run store at {_run_store_location()}: {type(exc).__name__}: "
            f"{exc}. The run store is the durable authority for every promoted "
            "run, so a row amended only in its own file would be read as the "
            "revision that amendment superseded; repair the store with "
            f"`python scripts/import_runs_into_store.py --project {project}` "
            "and amend the run again"
        ) from exc


def _run_files(project: str, root: str | Path | None = None) -> list[Path]:
    return sorted((ledger_path(project, root).parent / "runs").glob("*.json"))


def _folded_run_ids(
    incoming_runs: Sequence[Any],
    aggregate_runs: Sequence[Any],
    project: str,
    root: str | Path | None,
) -> list[str]:
    """Run ids the incoming rows carry that only their own file holds today.

    A row is the same record whether it is read from the aggregate or from the
    file under ``runs/``, so an incoming write that carries a row the aggregate
    does not hold while that row's file exists is about to copy a per-run record
    into the aggregate. The ids are returned sorted so a refusal names them
    stably, and a row the aggregate already holds is never counted: a write
    that keeps a row and edits it is the ordinary shape, not a fold, and
    :func:`_keep_run_files_identical` re-encodes the file to match it.
    """
    incoming = {
        str(row["run_id"])
        for row in incoming_runs
        if isinstance(row, Mapping) and row.get("run_id")
    }
    held = {
        str(row["run_id"])
        for row in aggregate_runs
        if isinstance(row, Mapping) and row.get("run_id")
    }
    on_disk = {path.stem for path in _run_files(project, root)}
    return sorted((incoming - held) & on_disk)


def _load_aggregate(
    project: str, root: str | Path | None
) -> tuple[dict[str, Any], int]:
    """Read the aggregate collections and their current version.

    An absent ledger is the ordinary state of a project that has run no workers
    yet, so it reads as an empty roster at version 0 rather than an error. A
    present ledger must carry list-valued collections: treating a malformed
    collection as empty would turn damaged history into a fresh start.
    """
    path = ledger_path(project, root)
    data, version = _store._load_json_envelope(path)
    if not path.exists():
        return {"members": [], "runs": [], "holds": []}, version
    members = data.get("members")
    runs = data.get("runs", [])
    holds = data.get("holds")
    malformed = [
        name
        for name, value in (("members", members), ("runs", runs), ("holds", holds))
        if not isinstance(value, list)
    ]
    if malformed:
        raise LedgerError(
            f"ledger for {project!r} at {path} is malformed: "
            f"{', '.join(malformed)} must be list-valued; refusing to read "
            "damaged history as an empty project"
        )
    return (
        {
            "members": list(members),
            "runs": [
                normalize_outside_scope_paths(row) if isinstance(row, Mapping) else row
                for row in runs
            ],
            "holds": list(holds),
        },
        version,
    )


def load_aggregate(
    project: str, root: str | Path | None = None
) -> tuple[dict[str, Any], int]:
    """Read the aggregate's own collections, never the union :func:`load` merges.

    A caller that intends to write the ledger reads through here: the union
    :func:`load` returns is the reader's view, and its run rows include every
    run that already owns a file under ``runs/``. Handing those rows back to
    :func:`write` would copy each of them into the tracked aggregate beside its
    own file, which :func:`write` refuses.

    A caller that has to decide from the whole history — an idle member's last
    dispatch, a row to patch — still reads :func:`load`, and passes the rows
    this returns, patched in place where the row is one of them, to the writer.
    """
    return _load_aggregate(project, root)


def _index_membership(connection: sqlite3.Connection) -> list[str]:
    """Every run id the index knows, including a file it could not decode.

    Membership is the union of the rows the aggregate carried and the run
    documents beside it, each counted once. A damaged document still occupies
    its name, so it counts: the directory holds a run by that name whether or
    not the index could decode its row. Both the header read and the membership
    read take this union, so the two cannot disagree about such a file.
    """
    return [
        str(row[0])
        for row in connection.execute(
            "SELECT run_id FROM aggregate_rows WHERE run_id IS NOT NULL "
            "UNION ALL SELECT name FROM records WHERE name NOT IN "
            "(SELECT run_id FROM aggregate_rows WHERE run_id IS NOT NULL)"
        )
    ]


def _open_current_index(
    project: str, root: str | Path | None
) -> tuple[sqlite3.Connection, dict[str, str]] | None:
    """Open the published index read-only, or ``None`` when it is not current.

    A snapshot is current while the aggregate it was built from is still the one
    on disk; once the aggregate has been replaced, the stamp it recorded names a
    revision the ledger has moved past. Both the last-good read and the
    membership read decide that here, from one stat, so an index trusted by one
    is trusted by the other. The caller owns the returned connection.
    """
    try:
        root = _shared_index_root(project, root)
    except (OSError, subprocess.SubprocessError):
        return None
    path = _run_index_path(project, root)
    if not path.is_file():
        return None
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.2)
    except (sqlite3.Error, OSError):
        return None
    try:
        meta = dict(connection.execute("SELECT name, payload FROM metadata"))
        if meta.get("stamp") != json.dumps(_file_identity(ledger_path(project, root))):
            connection.close()
            return None
    except (sqlite3.Error, OSError, ValueError, TypeError):
        connection.close()
        return None
    return connection, meta


def _indexed_run_ids(project: str, root: str | Path | None) -> set[str] | None:
    """Membership from the published run index, or ``None`` when it is not current.

    The answer is the ids the index already holds, read without decoding any
    stored payload. It is trusted only while two things hold: the aggregate's
    stat identity matches the one the index recorded, and every run file the
    directory holds carries the stat identity the index stored for it. A file
    added, removed or rewritten in place fails the second check, which is the
    same evidence :func:`_indexed_data` uses to decide what to rescan; the
    caller then takes its own read.

    This is deliberately not :func:`load`: a reader of membership must cost no
    more than the membership, and ``load`` rebuilds the index and decodes the
    rows a caller did not ask for.
    """
    try:
        root = _shared_index_root(project, root)
    except (OSError, subprocess.SubprocessError):
        return None
    opened = _open_current_index(project, root)
    if opened is None:
        return None
    connection, _meta = opened
    try:
        with contextlib.closing(connection):
            ids = set(_index_membership(connection))
            stored = dict(connection.execute("SELECT name, stamp FROM records"))
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return None
    snapshot = _run_snapshot(project, root)
    if len(snapshot) != len(stored):
        return None
    for source, stamp in snapshot:
        if stamp is None or stored.get(source.stem) != json.dumps(stamp):
            return None
    return ids


def run_ids(
    project: str, root: str | Path | None = None, *, use_index: bool = True
) -> set[str]:
    """Read store membership without decoding any run payload.

    The document index remains available when no store exists, for projects
    awaiting import. An existing store is authoritative even when empty.

    ``use_index=False`` reads membership from the committed sources alone —
    the aggregate and the run documents — because a cache rebuild compares its
    own membership against what the ledger holds. Asking a cache what its
    sources hold, through that cache, answers with the cache's own claim and
    can never detect that it is stale.
    """
    from reckon import run_store

    if use_index:
        stored = run_store.indexed_run_ids(project)
        if stored is not None:
            return stored
        current = _indexed_run_ids(project, root)
        if current is not None:
            return current
        if _run_index_path(project, root).is_file():
            data, _version = load(project, root, headers_only=True)
        else:
            data, _version = _load_aggregate(project, root)
    else:
        data, _version = _load_aggregate(project, root)
    return {
        str(record["run_id"])
        for record in data["runs"]
        if isinstance(record, Mapping) and record.get("run_id")
    } | {path.stem for path in _run_files(project, root)}


# The index stores file-derived values only. Every access checks file metadata,
# including ctime, so edits with a preserved mtime still invalidate the row.
# The version moves when what the index extracts from a row moves, because a
# warm index is never re-read from its sources: a row already indexed keeps the
# column it was built with. Version 7 extracts a row's plan through the
# dispatch fallback :func:`row_plan` reads, so every row written before it is
# re-extracted from the payload it already holds. Version 8 moves the picker
# projection onto that same answer: :func:`picker_record` now carries the plan
# ``row_plan`` resolves, so a reader of a projected row sees a brief-carried
# run under its plan rather than under the empty field the projection used to
# hold. An index built before it keeps the old projection for every unchanged
# run file, so the version must move for those rows to be re-extracted.
_RUN_INDEX_VERSION = 8

# The metadata key an index uses to carry the resolved ledger path it indexes.
# It is written when the index is built, so a sweep can identify an index whose
# checkout has since been removed without reading the ledger it once served.
LEDGER_INDEX_PATH_KEY = "ledger_path"


def _file_identity(path: Path) -> tuple[int, int, int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino


# The write generation, and the two index metadata members that stand in for
# the per-document stat walk. The generation is owned by the store, which keeps
# one file per project under the crew home, keyed by the project alone. A path
# keyed on the index directory would not do: a writer whose cache directory
# falls back to the user cache and a reader using the configured directory
# would then hold different files, and the write would never reach the reader.
# Keying on the project alone also keeps the token out of the checkout, where a
# marker no write commits would leave every session's tree dirty.
_GENERATION_MEMBER = "generation"
_RUNS_DIRECTORY_MEMBER = "runs_directory"
# The store reads an absent counter as this value. The ledger reads it as "no
# key": a project no ledger write has touched has nothing to compare, so its
# index must go back to the documents rather than trust stamps it cannot check.
_ABSENT_GENERATION = "none"


def ledger_generation_path(project: str) -> Path:
    """The file the store keeps one project's ledger-write generation in."""
    return _store.ledger_write_generation_path(project)


def ledger_generation(project: str) -> str | None:
    """The project's ledger-write generation, or ``None`` when none was recorded.

    The counter is the ledger's own, so only a ledger write advances it. A plan
    write — a promotion's plan record, a comment, a section edit — writes no
    run document, and a reader keyed on it would pay a full index rebuild for
    an unrelated write.

    The store reads an absent counter as ``"none"``. That value must not key a
    reuse: a ledger whose documents were all written by something that never
    bumped — a project this code has not written since the key existed, or a
    writer outside every ledger write path — has no generation to compare, and
    the only safe reading of that is to walk the documents as before. ``None``
    is the "read the documents" case, so absence keeps its old meaning while a
    counter that exists is compared by equality.
    """
    generation = _store.read_ledger_write_generation(project)
    return None if generation == _ABSENT_GENERATION else generation


def _bump_generation(project: str) -> None:
    """Advance the project's write generation after a ledger write.

    Every ledger write path calls this once its own files are in place. A
    reader compares the value it finds with the one its index recorded; an
    unequal value sends it back to the documents, which is the only thing a
    write has to signal. The advance is the store's own, so a write made by one
    process is visible to every reader of the project on every node.

    The store suppresses a failed advance so a plan write is never failed by its
    cache key. A ledger write cannot afford that indifference: an unchanged
    counter is indistinguishable from a write that never happened, and the next
    read would reuse stamps for a document it no longer matches. So the advance
    is verified here, and a counter that did not move is removed — an absent
    counter reads as no key, which sends every reader back to the documents.

    Removal is attempted, never required. A crew home that refuses writes is the
    ordinary state of a fenced worker, and there the counter it protects is
    absent anyway, so readers walk. Failing the write instead would break every
    ledger write in such a process to defend against a stale counter it does not
    have. The store keeps its own lenient behaviour for its other callers, which
    is why the verification lives here and not in the owner.
    """
    before = _store.read_ledger_write_generation(project)
    _store.advance_ledger_write_generation(project)
    if _store.read_ledger_write_generation(project) != before:
        return
    with contextlib.suppress(OSError):
        ledger_generation_path(project).unlink()


def _index_record_written_document(
    project: str,
    root: str | Path | None,
    record: Mapping[str, Any],
    target: Path,
) -> None:
    """Publish one document this write touched into the index the next read reuses.

    Completing a run appends its row and then amends it, and each of those
    advances the write generation. Without this the read that follows cannot
    match the generation its index recorded and falls back to walking every
    document the project ever recorded — one remote stat per run, which is what
    a completion was measured spending its minutes on.

    The document this write touched is the only one it changes, so its row is
    written here and the two stamps the reuse compares are recorded beside it.
    Writes that touch no document, or that write many at once, still leave the
    recorded stamps behind and send the next read back to the documents exactly
    as before; so does a generation that could not be advanced, which reads as
    absent here and is therefore never recorded.

    The run directory's own identity is recorded only after checking that its
    entries are the ones the index already holds plus this document. A peer that
    wrote in between makes that check fail, and the stamps are then left alone,
    so the next read walks and sees the peer's document.

    Any failure is a miss, never an error: the read that follows walks, which is
    the behaviour it had before this existed.
    """
    try:
        path = _run_index_path(project, root)
        if not path.exists():
            return
        runs_directory = ledger_path(project, root).parent / "runs"
        stamp = _file_identity(target)
        if stamp is None:
            return
        names = {
            entry.name[: -len(".json")]
            for entry in os.scandir(runs_directory)
            if entry.name.endswith(".json")
        }
        with contextlib.closing(sqlite3.connect(path, timeout=0.2)) as connection:
            indexed = {
                name for (name,) in connection.execute("SELECT name FROM records")
            }
            if names != indexed | {target.stem}:
                return
            generation = ledger_generation(project)
            runs_stamp = json.dumps(_file_identity(runs_directory))
            with connection:
                connection.execute(
                    "INSERT OR REPLACE INTO records "
                    "(name, stamp, activity, payload, picker, plan) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        target.stem,
                        json.dumps(stamp),
                        run_activity_seconds(record),
                        json.dumps(dict(record), sort_keys=True, separators=(",", ":")),
                        json.dumps(picker_record(record), separators=(",", ":")),
                        row_plan(record),
                    ),
                )
                if generation is not None:
                    connection.execute(
                        "INSERT OR REPLACE INTO metadata VALUES (?, ?)",
                        (_GENERATION_MEMBER, generation),
                    )
                connection.execute(
                    "INSERT OR REPLACE INTO metadata VALUES (?, ?)",
                    (_RUNS_DIRECTORY_MEMBER, runs_stamp),
                )
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return


def _run_snapshot(project: str, root: str | Path | None) -> list[tuple[Path, Any]]:
    paths = _run_files(project, root)
    # Metadata lives remotely on a shared filesystem. Bound concurrency while
    # checking every file: directory mtime cannot detect an in-place edit.
    if len(paths) > 32:
        with ThreadPoolExecutor(max_workers=8) as pool:
            stamps = list(pool.map(_file_identity, paths))
    else:
        stamps = [_file_identity(path) for path in paths]
    return list(zip(paths, stamps, strict=True))


def input_stamp(project: str, root: str | Path | None = None) -> str | None:
    """Content-change key for aggregate, additions, removals and in-place edits."""
    aggregate = ledger_path(project, root).resolve()
    snapshot = _run_snapshot(project, root)
    aggregate_identity = _file_identity(aggregate)
    if aggregate_identity is None:
        # An absent aggregate is a valid empty roster; unreadable metadata is
        # not evidence of absence and must forfeit caching.
        try:
            aggregate.stat()
        except FileNotFoundError:
            pass
        except OSError:
            return None
        else:
            return None
    if any(stamp is None for _, stamp in snapshot):
        return None
    value = [
        str(aggregate),
        aggregate_identity,
        [(path.name, stamp) for path, stamp in snapshot],
    ]
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def _default_cache_root() -> Path:
    """The user cache root: the pick cache resolved with no configured home.

    ``client`` is the one kind :func:`_store.cache_root` resolves without
    consulting the configuration home, so the directory above it is the reckon
    user cache root — ``$XDG_CACHE_HOME/reckon`` or ``~/.cache/reckon``.
    Asking ``_store`` for it keeps one owner for that rule instead of a second
    copy of it here.
    """
    return _store.cache_root("client").parent


def _index_directory() -> Path:
    """The directory a run index is published into.

    The configured pick cache sits inside the configuration home whenever that
    home is named, and the fleet mounts the configuration home read-only around
    worker launches. An index has to be creatable to be read: a process that
    cannot open one there pays a full scan of every run file on each read,
    because no index exists for the last-good fallback to serve. So an index
    whose configured directory exists and is not writable is published to the
    user cache directory instead. Both spellings hash the ledger path into the
    filename, so a reader outside the fence finds the index built inside it.
    """
    configured = _store.cache_root("pick-input")
    if configured.is_dir() and not os.access(configured, os.W_OK):
        return _default_cache_root()
    return configured


def _ledger_repository(
    project: str, root: str | Path | None
) -> tuple[Path, Path, Path] | None:
    """The common git directory, checkout and tree-relative ledger path.

    A checkout claims the ledger only when its own state path for the project
    is this same file. A resolution from the configured home can sit beneath a
    checkout that does not own it — a home inside a repository, a temporary
    directory a test's fixture builds inside one — and re-homing that ledger to
    ``<checkout>/docs/state`` would read an index of a history nobody wrote.
    """
    source = ledger_path(project, root).resolve()
    for checkout in source.parents:
        if not (checkout / ".git").exists():
            continue
        if ledger_path(project, checkout).resolve() != source:
            continue
        git_dir = _git_directory(checkout)
        if git_dir is not None:
            return (
                _common_git_directory(git_dir).resolve(),
                checkout,
                source.relative_to(checkout),
            )
    return None


def _ledger_content(project: str, root: Path) -> tuple[Any, ...]:
    """Compare ledger bytes across trees, memoising unchanged file digests."""
    aggregate = ledger_path(project, root)
    snapshot = _run_snapshot(project, root)
    stamp = _file_identity(aggregate)
    content = (
        file_memo.content_digest(aggregate) if stamp is not None else None,
        tuple((path.name, file_memo.content_digest(path)) for path, _ in snapshot),
    )
    if stamp != _file_identity(aggregate) or snapshot != _run_snapshot(project, root):
        raise OSError("ledger changed while comparing worktrees")
    return content


def _shared_index_root(project: str, root: str | Path | None) -> str | Path | None:
    """Use the main tree's index only for byte-identical worktree ledgers.

    A differing worktree reads through the source files instead of replacing a
    shared index with its private history. Resolving git's pointer files avoids
    a subprocess for ordinary checkouts and linked worktrees.
    """
    repository = _ledger_repository(project, root)
    if repository is None:
        return root
    common, checkout, _relative = repository
    if common.name == ".git":
        shared = common.parent
    else:
        # A separate git directory need not sit beneath its main checkout.
        # Git's worktree registry names that checkout first, including when its
        # .git marker points outside the tree.
        result = subprocess.run(
            ["git", "--git-dir", str(common), "worktree", "list", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        shared = Path(result.stdout.splitlines()[0].removeprefix("worktree "))
    if checkout != shared and _ledger_content(project, checkout) != _ledger_content(
        project, shared
    ):
        raise OSError("worktree ledger differs from repository ledger")
    return shared


def _run_index_path(project: str, root: str | Path | None) -> Path:
    """The index shared by one repository and tree-relative ledger path.

    The name carries the projection version, so a reader built at a different
    version keeps its own file. Many processes on a host run older code — a
    session server that predates a release, the producer, peer agents — and a
    shared name would make each version's reader drop and rebuild the other's
    tables on its first read, seconds of work per switch until every one has
    restarted. A version-named file lets both read a complete index, and the
    drop-on-mismatch guard inside a file still refuses a stale one.
    """
    repository = _ledger_repository(project, root)
    source = (
        json.dumps([str(repository[0]), str(repository[2])])
        if repository is not None
        else str(ledger_path(project, root).resolve())
    )
    identity = hashlib.sha256(source.encode()).hexdigest()
    return _index_directory() / f"ledger-{identity}-v{_RUN_INDEX_VERSION}.sqlite"


def _checkout_index_path(project: str, root: str | Path | None) -> Path:
    """The path-keyed private cache a checkout's release may remove."""
    source = str(ledger_path(project, root).resolve())
    identity = hashlib.sha256(source.encode()).hexdigest()
    return _index_directory() / f"ledger-{identity}-v{_RUN_INDEX_VERSION}.sqlite"


def recorded_ledger_path(index: str | Path) -> str | None:
    """The ledger path an index records, or ``None`` when it records none.

    Read without creating an index: a cache file that is absent, unreadable,
    corrupt or written by an older schema has no recorded path, which is a
    distinct state from one whose recorded checkout is gone.
    """
    try:
        connection = sqlite3.connect(
            f"file:{Path(index)}?mode=ro", uri=True, timeout=0.2
        )
        with contextlib.closing(connection):
            row = connection.execute(
                "SELECT payload FROM metadata WHERE name=?", (LEDGER_INDEX_PATH_KEY,)
            ).fetchone()
    except (OSError, sqlite3.Error):
        return None
    return str(row[0]) if row and row[0] else None


def _index_stamp_members(
    project: str, root: str | Path | None = None
) -> dict[str, Any]:
    """Every member of the ledger index stamp, keyed by member name.

    One owner for the member set. :func:`index_stamp` renders these members as
    the ordered list its positional callers read, and :func:`index_state_stamp`
    returns the same members keyed by name. A member added here reaches both, so
    a member added to the stamp can no longer be invisible to a caller that
    compares by name. The insertion order of this mapping is the order
    :func:`index_stamp` returns.
    """
    aggregate = ledger_path(project, root)
    return {
        "aggregate": str(aggregate.resolve()),
        "version": _RUN_INDEX_VERSION,
        "aggregate_identity": _file_identity(aggregate),
        "runs_identity": _file_identity(aggregate.parent / "runs"),
        "index_identity": _file_identity(_run_index_path(project, root)),
    }


# The index file's own identity: a read refreshes that file, so its identity
# moves across every refresh without the ledger behind it changing. A caller
# keyed on the ledger's state omits this member by name.
_INDEX_IDENTITY_MEMBER = "index_identity"


def index_stamp(project: str, root: str | Path | None = None) -> list[Any]:
    """Constant-cost key for the last indexed content and atomic ledger writes.

    The index changes when a reader observes an in-place edit. Aggregate writes
    and atomic per-run replacements also move the source or directory stamp,
    so a profile cache notices them before another reader refreshes the index.
    """
    return list(_index_stamp_members(project, root).values())


def index_state_stamp(project: str, root: str | Path | None = None) -> dict[str, Any]:
    """The ledger index members a read is a reading of, keyed by member name.

    The same member set :func:`index_stamp` renders, derived from the one owner
    of that set, without the index file's own identity: a read refreshes that
    file, so its identity moves across every refresh while the ledger behind it
    is unchanged, and a caller keyed on the state of the ledger must not move
    with it.

    Members are keyed by name so a caller compares the state it means by name.
    The index identity is omitted by name, so a member added to the set ahead of
    it cannot displace that omission, and a member added to the set reaches this
    record without a second list to keep in step.
    """
    members = _index_stamp_members(project, root)
    members.pop(_INDEX_IDENTITY_MEMBER, None)
    return members


# Persist exactly the history fields consumed by picker outcomes, return times,
# attempts and budget readers. Full records remain available to other callers.
_PICKER_FIELDS = (
    "run_id",
    "node",
    "plan",
    "section",
    "backend",
    "agent",
    "member",
    "role",
    "spec_level",
    "gate",
    "failure_classification",
    "completed_at",
    "completed_at_source",
    "dispatched_at",
    "observed_at",
    "terminal_at",
    "started_at",
    "created_at",
    "time_budget",
    "wall_seconds",
    "budget",
    "throughput",
    "lane_receipt",
)


def picker_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Project a full record onto the inputs the picker consumes.

    The plan is the answer :func:`row_plan` gives rather than the row's own
    field, because the projection drops the two places a brief-carried dispatch
    records the same fact — its impl move and its node definition. A reader of
    a projected row would otherwise see a run dispatched with a brief as naming
    no plan, which is the copy of a fact this projection exists to avoid
    keeping.
    """
    projection = {key: record[key] for key in _PICKER_FIELDS if key in record}
    projection["plan"] = row_plan(record)
    return projection


# The rows one process has already decoded from a project's store, so a repeat
# read decodes only what was promoted since. An entry is keyed by the store, the
# project and the projection, because a picker-projected row and a full record
# are different answers to the same history and neither can be derived from the
# other once decoded (the picker projection leaves out fields the full record
# keeps). It holds the token its rows were read under, the per-row signature the
# store answered at that read, the decoded rows, and the sequence number the
# store had reached, so the next read asks only for the rows written since.
_Entry = tuple[
    tuple[Any, ...],
    dict[str, tuple[Any, ...]],
    dict[str, dict[str, Any]],
    int,
]

# How many stored histories one process keeps: eight projects, each read
# through both the picker projection and the full record. Each entry holds a
# project's decoded rows, so the bound is what stops a monitor that reads many
# projects from holding every project's history at once; a read whose entry was
# evicted decodes its project's rows again, exactly as every read used to.
# The container is :func:`reckon.file_memo.bounded_map`'s: the repository's own
# bounded map, which holds the lock over a read or a replacement and is emptied
# by ``file_memo.clear()`` like every other memo in the process, so this module
# keeps no eviction loop and no lock of its own.
_MAX_STORED_HISTORIES = 16

_HELD_HISTORIES: file_memo.BoundedMap[_Entry] = file_memo.bounded_map(
    "stored-history", limit=_MAX_STORED_HISTORIES
)


def clear_stored_history() -> None:
    """Forget every history this process decoded from a run store."""
    _HELD_HISTORIES.clear()


def _held_history(key: tuple[str, str, bool]) -> _Entry | None:
    """The entry one history holds now, or ``None`` when it holds none."""
    return _HELD_HISTORIES.get(key)


def _hold_history(key: tuple[str, str, bool], entry: _Entry) -> None:
    """Replace one history's entry in a single store."""
    _HELD_HISTORIES.put(key, entry)


def _history_token(project: str, target: Path, *, run_store: Any) -> tuple[Any, ...]:
    """What one stored history is a reading of: the store, its archive and writes.

    The store's own change stamp moves on every write to it, including an
    in-place update, and the archive is a second file a retirement writes. The
    project's ledger-write generation is per project, so a write for another
    project moves the stamps without moving that.
    """
    return (
        run_store.store_stamp(target),
        run_store.store_stamp(run_store._archive_path(target)),
        ledger_generation(project),
    )


def _stored_rows(
    project: str,
    *,
    target: Path,
    run_ids: Iterable[str] | None,
    picker_only: bool,
) -> list[dict[str, Any]]:
    """Decode the named rows, or every row when none are named."""
    from reckon import run_store

    stored = run_store.stored_run_rows(
        project,
        path=target,
        run_ids=None if run_ids is None else sorted(run_ids),
        fields=_PICKER_FIELDS if picker_only else None,
    )
    return list(stored or ())


def _stored_auxiliary(project: str, root: str | Path | None) -> dict[str, Any]:
    """The roster and holds a stored history is read beside.

    The store's imported projection wins, as it does through :func:`load`, and
    the committed aggregate answers a project the store holds no import for.
    """
    from reckon import run_store

    data, aggregate_version = _aggregate_headers(project, root)
    stored = run_store.read_auxiliary(project)
    auxiliary, _version = stored or (
        {"members": data["members"], "holds": data["holds"]},
        aggregate_version,
    )
    return auxiliary


def _handed_rows(rows: Mapping[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """One answer, in promotion order, with a dict of its own for every row.

    The held history keeps the rows it decoded, so an answer that shared them
    would let a caller change what the next reader is handed; :func:`load`
    always handed out dicts of its own, and every reader keeps that. The values
    inside a row are shared, which is what a reader of a record expects.
    """
    return sorted((dict(row) for row in rows.values()), key=promotion_order_key)


def stored_history(
    project: str,
    root: str | Path | None = None,
    *,
    picker_only: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
    """Read a project's stored history, decoding only rows new since the last read.

    A process that holds no previous read reads the project's rows once; every
    later read decodes only the rows whose signature moved since — an inserted
    promotion, a retirement into the archive, or a rewrite that changed an
    indexed column or the encoded size of the record. The answer is the same
    one :func:`load` gives for the store's share of the history, so a caller
    keeps the store as the authority for it, and the roster and holds beside
    the rows are read fresh so an unchanged row still answers with the
    attribution the current roster gives it.

    A signature cannot see a rewrite that both stays inside the unindexed
    durable fields and encodes to the same number of bytes. The project's write
    generation covers that: a read whose generation moved while no signature
    did is answered by decoding the project's rows again rather than from the
    rows it holds.

    None means the store holds no rows for this project, so a caller falls back
    to the committed ledger exactly as :func:`load` does when the store answers
    nothing.
    """
    from reckon import run_store

    target = run_store.store_path()
    key = (str(target), project, picker_only)
    token = _history_token(project, target, run_store=run_store)
    held = _held_history(key)
    if held is not None and held[0] == token:
        return _handed_rows(held[2]), _stored_auxiliary(project, root)

    # A held history names the sequence number its rows were read at, so an
    # incremental read asks only for the rows written since rather than for the
    # project's whole signature.
    cursor = None if held is None else held[3]
    signature = run_store.stored_run_signature(project, path=target, since=cursor)
    if signature is None:
        return None
    moved = {str(row[0]): row for row in signature}
    # The rows this read has to decode: everything when nothing is held, and
    # otherwise only those whose signature moved. A row the answer reports as
    # absent is a deletion, and is dropped from what is held.
    wanted: list[str] | None
    if held is None:
        current = moved
        rows: dict[str, dict[str, Any]] = {}
        wanted = None
    else:
        current = dict(held[1])
        for run_id, row in moved.items():
            if row[13]:
                current[run_id] = row
            else:
                current.pop(run_id, None)
        rows = {run_id: row for run_id, row in held[2].items() if run_id in current}
        wanted = sorted(
            run_id
            for run_id, row in moved.items()
            if run_id in current and held[1].get(run_id) != row
        )
        if not wanted and held[0][2] != token[2]:
            # The project's generation moved and no row the store's signature
            # reported did. Read the project's whole signature and decode its
            # rows again rather than answer from what it does not hold.
            full = run_store.stored_run_signature(project, path=target)
            if full is None:
                return None
            current = {str(row[0]): row for row in full}
            rows = {run_id: row for run_id, row in held[2].items() if run_id in current}
            wanted = None
    decoded = {
        str(row.get("run_id")): row
        for row in _stored_rows(
            project, target=target, run_ids=wanted, picker_only=picker_only
        )
    }
    rows.update({run_id: row for run_id, row in decoded.items() if run_id})
    if not rows:
        return None
    complete = wanted is None or all(run_id in decoded for run_id in wanted)
    answer = _handed_rows(rows)
    auxiliary = _stored_auxiliary(project, root)
    reached = max(
        [0 if cursor is None else cursor, *(int(row[14]) for row in moved.values())]
    )
    # Kept only when no write landed under the read and every row this read
    # asked for arrived: a row promoted between the signature and the rows, or
    # one that vanished under them, would otherwise be cached as already seen.
    if complete and _history_token(project, target, run_store=run_store) == token:
        _hold_history(key, (token, current, rows, reached))
    return answer, auxiliary


def picker_runs(project: str, root: str | Path | None = None) -> list[dict[str, Any]]:
    """Read projected history without decoding retained full payloads."""
    stored = stored_history(project, root, picker_only=True)
    if stored is not None:
        return stored[0]
    data, _version = load(project, root, True)
    return data["runs"]


# One sweep reads a per-run document through several readers — the ledger's own
# :func:`_read_run` and the held-worktree scan in
# :mod:`reckon.crew.obligations` both decode every run file — so the decode is
# held in :mod:`reckon.file_memo`, the repository's one memo for a parse keyed
# on a file's stat identity. It is keyed on the file rather than on anything
# the sweep knows, so it survives between two sweeps of the same process, and a
# document that cannot be read is parsed uncached and so reads as absent exactly
# as it always did.
_RUN_DOCUMENT_KIND = "ledger-run"


def read_document(source: Path) -> Any:
    """Decode one JSON document, reusing the parse while its file is unchanged."""
    return file_memo.memoized(
        _RUN_DOCUMENT_KIND,
        source,
        lambda: json.loads(source.read_text(encoding="utf-8")),
    )


def _read_run(source: Path) -> dict[str, Any]:
    try:
        record = read_document(source)
    except OSError as exc:
        raise LedgerError(
            f"cannot read run {source.stem!r} at {source}: {exc}"
        ) from exc
    except ValueError as exc:
        raise DamagedRunRecordError(
            f"cannot read run {source.stem!r} at {source}: {exc}"
        ) from exc
    if not isinstance(record, dict) or record.get("run_id") != source.stem:
        raise DamagedRunRecordError(
            f"run {source.stem!r} at {source} must hold its own run_id"
        )
    # The row's outside-scope key is mapped on the way in, so a document written
    # before the key was renamed reaches every reader under the current one and
    # the retired spelling is never carried into a later write.
    return normalize_outside_scope_paths(record)


def run_activity_seconds(record: Mapping[str, Any]) -> float | None:
    """The newest usable dispatch, launch or completion instant on a row."""
    stamps = []
    for key in ("launched_at", "created_at", "dispatched_at", "completed_at"):
        value = record.get(key)
        if isinstance(value, datetime):
            parsed = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        else:
            parsed = parse_utc(value)
        if parsed is not None:
            stamps.append(parsed.timestamp())
    return max(stamps) if stamps else None


def row_plan(record: Any) -> str:
    """The plan a row belongs to, in the form its own readers compare against.

    An absent plan is the empty string rather than NULL, so one equality
    answers the question a plan-filtered read asks and a row without a plan can
    never be returned for a named plan.

    A run dispatched with a brief records no top-level ``plan`` at all, and a
    dispatch that carries a brief is not a run without a plan: the run still
    names the plan and section it was dispatched for. So the row's own field is
    read first, and two places a dispatch records the same fact answer for a row
    that has none — the impl move the run reported, then the node definition it
    ran. The impl move is read before the definition because the definition is
    wide detail a later rotation may wash out, while the impl move is durable;
    reading the durable copy first keeps one row's plan the same before and
    after that rotation. A row naming no plan in any of the three is still the
    empty string, so it is returned for no plan.
    """
    if not isinstance(record, Mapping):
        return ""
    own = str(record.get("plan") or "").strip()
    if own:
        return own
    for key in ("impl_move", "node_definition"):
        block = record.get(key)
        if isinstance(block, Mapping):
            plan = str(block.get("plan") or "").strip()
            if plan:
                return plan
    return ""


def _active_records(records: Iterable[Any], boundary: float) -> list[dict[str, Any]]:
    return [
        record
        for record in records
        if isinstance(record, Mapping)
        and (moment := run_activity_seconds(record)) is not None
        and moment >= boundary
    ]


def _payload_slot(
    connection: sqlite3.Connection,
    *,
    headers_only: bool,
    activity_since: float | None,
    plan: str | None = None,
) -> tuple[
    dict[tuple[str, bool, float | None, str | None], tuple[dict[str, Any], int]] | None,
    tuple[str, bool, float | None, str | None] | None,
    tuple[dict[str, Any], int] | None,
]:
    """The read pass's slot for this read, and what it already holds.

    One owner for the key, so the refreshing read and the read-pass reader
    cannot disagree about what counts as the same payload. Outside a region
    there is no slot and every read decodes the index for itself.
    """
    region = _PAYLOAD_REGION.get()
    if region is None:
        return None, None, None
    database = connection.execute("PRAGMA database_list").fetchone()[2]
    key = (str(database), bool(headers_only), activity_since, plan)
    held = region.get(key)
    if held is None and plan is not None and not headers_only:
        held = _plan_slice(region, (str(database), False, activity_since, None), plan)
        if held is not None:
            region[key] = held
    return region, key, held


def _plan_slice(
    region: dict[
        tuple[str, bool, float | None, str | None], tuple[dict[str, Any], int]
    ],
    unfiltered_key: tuple[str, bool, float | None, str | None],
    plan: str,
) -> tuple[dict[str, Any], int] | None:
    """One plan's rows, sliced from a wider payload the read pass already holds.

    A plan-filtered read is otherwise a decode of its own, so a batch that
    reads the whole ledger and then each entry's plan pays a decode per read
    shape. The unfiltered payload carries every row, so the plan's rows are
    filtered and ordered here instead of read again. The order matches the
    SQL path's: the unfiltered read preserves completion order, and re-sorting
    the selected rows is stable over it, so the same ties break the same way.
    """
    wider = region.get(unfiltered_key)
    if wider is None:
        return None
    data, version = wider
    runs = [row for row in data["runs"] if row_plan(row) == plan]
    runs.sort(key=promotion_order_key)
    return {**data, "runs": runs}, version


def _index_payload(
    connection: sqlite3.Connection,
    meta: Mapping[str, str],
    *,
    headers_only: bool,
    picker_only: bool,
    activity_since: float | None = None,
    plan: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Decode one index's stored payloads into the union :func:`load` returns.

    Shared by the refreshing read and the last-good read, so a mtime-moved
    index is decoded by exactly the same rules as a freshly refreshed one.

    Inside :func:`index_reuse` the decode is held in the read pass: a reader
    asking for the picker projection is answered from a payload an earlier
    reader already decoded, so one batch that reads history through the picker
    and again in full pays for a single decode rather than one per projection.
    The full payload carries every field the picker keeps, so the projection is
    derived from it with :func:`picker_record` rather than read again.
    """
    data = json.loads(meta["header"])
    if not isinstance(data, dict) or not all(
        isinstance(data.get(name), list) for name in ("members", "holds")
    ):
        raise ValueError("invalid index header")
    version = int(meta["version"])
    if headers_only and activity_since is None and plan is None:
        data["runs"] = [{"run_id": run_id} for run_id in _index_membership(connection)]
        return data, version
    region, key, held = _payload_slot(
        connection,
        headers_only=headers_only,
        activity_since=activity_since,
        plan=plan,
    )
    if held is not None:
        return _project_payload(held, picker_only=picker_only)
    column = "payload" if region is not None or not picker_only else "picker"
    # Select by an indexed scalar before fetching payload overflow pages, so a
    # read for one plan decodes no other plan's payloads.
    predicates: list[str] = []
    parameters: list[Any] = []
    if activity_since is not None:
        predicates.append("activity >= ?")
        parameters.append(activity_since)
    if plan is not None:
        predicates.append("plan = ?")
        parameters.append(plan)
    aggregate_filter = f" WHERE {' AND '.join(predicates)}" if predicates else ""
    document_filter = "".join(f" AND {clause}" for clause in predicates)
    data["runs"] = [
        normalize_outside_scope_paths(json.loads(row[0]))
        for row in connection.execute(
            f"SELECT {column} FROM aggregate_rows{aggregate_filter} ORDER BY ordinal",  # noqa: S608 - fixed fragments
            parameters,
        )
    ]
    extra = [
        normalize_outside_scope_paths(json.loads(row[0]))
        for row in connection.execute(
            f"SELECT {column} FROM records WHERE payload IS NOT NULL AND name NOT IN "  # noqa: S608 - fixed column names
            "(SELECT run_id FROM aggregate_rows WHERE run_id IS NOT NULL)"
            f"{document_filter} ORDER BY name",
            parameters,
        )
    ]
    if extra:
        data["runs"].extend(extra)
    # Even excluded documents trigger promotion ordering in an unfiltered read.
    # Preserve that order so equal activity stamps select the same author.
    has_documents = bool(extra) or (
        activity_since is not None
        and connection.execute(
            "SELECT 1 FROM records WHERE payload IS NOT NULL AND name NOT IN "
            "(SELECT run_id FROM aggregate_rows WHERE run_id IS NOT NULL) LIMIT 1"
        ).fetchone()
        is not None
    )
    if has_documents or plan is not None:
        data["runs"].sort(key=promotion_order_key)
    if headers_only:
        data["runs"] = [{"run_id": row["run_id"]} for row in data["runs"]]
    if region is not None and key is not None:
        region[key] = (data, version)
        if picker_only:
            return _project_payload((data, version), picker_only=True)
    return data, version


def _decode_payload(
    connection: sqlite3.Connection,
    meta: Mapping[str, str],
    *,
    headers_only: bool,
    picker_only: bool,
    activity_since: float | None = None,
    plan: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Decode an index payload once per read pass, however it is projected.

    A read pass that asks for the same index twice — once through the picker
    projection and once in full — is answered by one decode. A held full
    payload already carries every field the picker keeps, so the projection is
    derived from it instead of decoding the index again.
    """
    _, _, held = _payload_slot(
        connection,
        headers_only=headers_only,
        activity_since=activity_since,
        plan=plan,
    )
    if held is not None:
        return _project_payload(held, picker_only=picker_only)
    return _index_payload(
        connection,
        meta,
        headers_only=headers_only,
        picker_only=picker_only,
        **({"activity_since": activity_since} if activity_since is not None else {}),
        **({"plan": plan} if plan is not None else {}),
    )


def _project_payload(
    held: tuple[dict[str, Any], int], *, picker_only: bool
) -> tuple[dict[str, Any], int]:
    """Answer one read from a payload another read in the region decoded.

    A full decode answers both projections: the picker keeps a subset of the
    fields a full row carries, so the projection is derived rather than read
    from the index again. The projected result is rebuilt here rather than
    mutating the held payload, because the same decode answers later readers.
    """
    data, version = held
    if not picker_only:
        return data, version
    projected = {name: value for name, value in data.items() if name != "runs"}
    projected["runs"] = [picker_record(row) for row in data["runs"]]
    return projected, version


def _indexed_damaged_paths(
    connection: sqlite3.Connection, project: str, root: str | Path | None
) -> tuple[Path, ...]:
    runs = ledger_path(project, root).parent / "runs"
    return tuple(
        runs / f"{name}.json"
        for (name,) in connection.execute(
            "SELECT name FROM records WHERE payload IS NULL ORDER BY name"
        )
    )


def _last_good_index_data(
    project: str,
    root: str | Path | None,
    *,
    headers_only: bool,
    picker_only: bool,
    activity_since: float | None = None,
    plan: str | None = None,
) -> tuple[dict[str, Any], int, float] | None:
    """Read the last published index without refreshing it, and its age.

    A refresh the writer refused — a concurrent edit, a locked index, an
    unwritable cache directory — must not make every reader pay a full scan of
    the aggregate. The index the last successful refresh published is a
    complete, self-consistent snapshot of the history as of that refresh, so it
    is read here instead, together with the number of seconds since it was
    written. Absent or unreadable or malformed, it reads as ``None`` and the
    caller keeps its existing fallback.

    A snapshot is last-good only while the aggregate it was built from is still
    the one on disk. Once the aggregate has been replaced, the stamp it recorded
    names a revision the ledger has moved past, and serving the snapshot would
    hand the caller history the aggregate contradicts — the empty view a
    promotion's own read publishes before it writes, held by a later reader
    whose refresh was refused under a peer's lock. The aggregate's identity is a
    stat rather than a parse, so a moved aggregate is detected here and the
    caller falls through to the aggregate itself; an unchanged one still avoids
    the scan.
    """
    opened = _open_current_index(project, root)
    if opened is None:
        return None
    connection, meta = opened
    try:
        with contextlib.closing(connection):
            refreshed_at = float(meta["refreshed_at"])
            data, version = _index_payload(
                connection,
                meta,
                headers_only=headers_only,
                picker_only=picker_only,
                **(
                    {"activity_since": activity_since}
                    if activity_since is not None
                    else {}
                ),
                **({"plan": plan} if plan is not None else {}),
            )
            damaged = _indexed_damaged_paths(connection, project, root)
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
        return None
    _report_damaged_run_records(project, damaged)
    # Copied before the caller stamps its age on the result: inside a reuse
    # region the payload is shared with every other reader of the pass, and a
    # key one caller adds must not reach the next.
    return dict(data), version, max(0.0, time.time() - refreshed_at)


# A derivation reads the ledger from several of its steps, and each read rebuilt
# the run index and decoded it again — the profile showed the index built twice
# inside one pass, for milliseconds-apart reads over files that had not moved.
# The first read in a region builds it and the rest are served the same result.
# Outside a region each read keeps the behaviour it has now.
_INDEX_REGION: ContextVar[
    dict[
        tuple[str, str, bool, bool, float | None, str | None],
        tuple[dict[str, Any], int, tuple[Path, ...]],
    ]
    | None
] = ContextVar("ledger_index_region", default=None)

#: One read pass's decoded payloads, keyed by the index database, the header
#: projection, the activity bound and the plan selection. The picker projection
#: is not in the key: it is a subset of a full payload, so one full decode
#: answers both.
_PAYLOAD_REGION: ContextVar[
    dict[tuple[str, bool, float | None, str | None], tuple[dict[str, Any], int]] | None
] = ContextVar("ledger_payload_region", default=None)


@contextlib.contextmanager
def index_reuse() -> Iterable[
    dict[
        tuple[str, str, bool, bool, float | None, str | None],
        tuple[dict[str, Any], int, tuple[Path, ...]],
    ]
]:
    """Build the run index once for every reader inside this region.

    A nested region joins the cache already open rather than starting a fresh
    one, so a read made while slicing a session's payload is served the index
    the derivation built.

    The pass also shares the pass's decoded payload, so a batch that reads
    history through the picker projection and again in full decodes the index
    once rather than once per projection. The payload cache is dropped with the
    region, so a read afterwards sees the index as it then stands.
    """
    active = _INDEX_REGION.get()
    if active is not None:
        yield active
        return
    cache: dict[
        tuple[str, str, bool, bool, float | None, str | None],
        tuple[dict[str, Any], int],
    ] = {}
    token = _INDEX_REGION.set(cache)
    payload_token = _PAYLOAD_REGION.set({})
    try:
        yield cache
    finally:
        _PAYLOAD_REGION.reset(payload_token)
        _INDEX_REGION.reset(token)


def _indexed_data(
    project: str,
    root: str | Path | None,
    *,
    headers_only: bool = False,
    picker_only: bool = False,
    activity_since: float | None = None,
    plan: str | None = None,
) -> tuple[dict[str, Any], int]:
    reuse = _INDEX_REGION.get()
    index_key = (
        str(project),
        str(root) if root is not None else "",
        headers_only,
        picker_only,
        activity_since,
        plan,
    )
    if reuse is not None and index_key in reuse:
        data, version, damaged = reuse[index_key]
        _report_damaged_run_records(project, damaged)
        return data, version
    try:
        root = _shared_index_root(project, root)
    except subprocess.SubprocessError as exc:
        raise OSError("cannot resolve repository ledger") from exc
    aggregate = ledger_path(project, root)
    aggregate_stamp = json.dumps(_file_identity(aggregate))
    # The per-document stat walk is the index's cache key, and it costs one
    # remote stat per run the project ever recorded. These two constant-cost
    # facts stand in for it: the write generation, which every ledger write
    # path bumps, and the run directory's own identity, which moves when a
    # document is added or removed by any writer. A read that matches both
    # reuses the stamps the index already holds.
    generation = ledger_generation(project)
    runs_stamp = json.dumps(_file_identity(aggregate.parent / "runs"))
    path = _run_index_path(project, root)
    index_source = str(ledger_path(project, root).resolve())
    path.parent.mkdir(parents=True, exist_ok=True)

    def update(connection: sqlite3.Connection) -> tuple[dict[str, Any], int]:
        # The transaction publishes stamps and payloads together. Aggregate and
        # split records remain independent sources, including their conflict check.
        with connection:
            # The context manager commits but does not begin a transaction.
            # Include schema writes so a cold read pays for one durable commit.
            connection.execute("BEGIN")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version != _RUN_INDEX_VERSION:
                for table in ("records", "aggregate_rows", "metadata"):
                    connection.execute(f"DROP TABLE IF EXISTS {table}")
                connection.execute(f"PRAGMA user_version={_RUN_INDEX_VERSION}")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS records "
                "(name TEXT PRIMARY KEY, stamp TEXT, activity REAL, payload TEXT, "
                "picker TEXT, plan TEXT)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS aggregate_rows "
                "(ordinal INTEGER PRIMARY KEY, run_id TEXT, activity REAL, "
                "payload TEXT, picker TEXT, plan TEXT)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS aggregate_identity ON aggregate_rows(run_id)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS aggregate_plan ON aggregate_rows(plan)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS record_plan ON records(plan)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS metadata "
                "(name TEXT PRIMARY KEY, payload TEXT)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS record_activity ON records(activity)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS aggregate_activity ON aggregate_rows(activity)"
            )
            meta = dict(connection.execute("SELECT name, payload FROM metadata"))
            recorded = dict(meta)
            # A read whose generation and run directory still match the ones
            # the index recorded reuses the stamps it holds, so it never walks
            # the documents. Anything else — a bump, an addition or removal,
            # or an index that recorded no generation — reads them as it
            # always has.
            reuse_documents = (
                generation is not None
                and recorded.get(_GENERATION_MEMBER) == generation
                and recorded.get(_RUNS_DIRECTORY_MEMBER) == runs_stamp
            )
            # The index records the ledger path it indexes, so a sweep can tell
            # an index whose checkout is gone from one merely stale: the path is
            # an identity, while a filename hash is opaque. Written here so any
            # index a reader touches carries it, including one built before this
            # row existed.
            if meta.get(LEDGER_INDEX_PATH_KEY) != index_source:
                connection.execute(
                    "INSERT OR REPLACE INTO metadata VALUES (?, ?)",
                    (LEDGER_INDEX_PATH_KEY, index_source),
                )
            aggregate_changed = meta.get("stamp") != aggregate_stamp
            if aggregate_changed:
                data, version = _load_aggregate(project, root)
                connection.execute("DELETE FROM aggregate_rows")
                connection.executemany(
                    "INSERT INTO aggregate_rows "
                    "(ordinal, run_id, activity, payload, picker, plan) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        (
                            i,
                            str(row["run_id"])
                            if isinstance(row, Mapping) and row.get("run_id")
                            else None,
                            run_activity_seconds(row)
                            if isinstance(row, Mapping)
                            else None,
                            json.dumps(row, sort_keys=True, separators=(",", ":")),
                            json.dumps(
                                picker_record(row) if isinstance(row, Mapping) else row,
                                separators=(",", ":"),
                            ),
                            row_plan(row),
                        )
                        for i, row in enumerate(data["runs"])
                    ],
                )
                meta = {
                    "stamp": aggregate_stamp,
                    "header": json.dumps(
                        {"members": data["members"], "holds": data["holds"]}
                    ),
                    "version": str(version),
                }
                connection.executemany(
                    "INSERT OR REPLACE INTO metadata VALUES (?, ?)", meta.items()
                )
            stored = dict(connection.execute("SELECT name, stamp FROM records"))
            changed = []
            documents = [] if reuse_documents else _run_snapshot(project, root)
            for source, stamp in documents:
                if stamp is None:
                    raise OSError(f"cannot stat run: {source}")
                encoded = json.dumps(stamp)
                prior = stored.pop(source.stem, None)
                if prior != encoded:
                    changed.append(source.stem)
                    try:
                        record = _read_run(source)
                    except DamagedRunRecordError as exc:
                        if _file_identity(source) != stamp:
                            raise OSError(
                                f"run changed during index read: {source}"
                            ) from exc
                        connection.execute(
                            "INSERT OR REPLACE INTO records (name, stamp) VALUES (?, ?)",
                            (source.stem, encoded),
                        )
                        continue
                    if _file_identity(source) != stamp:
                        # Refuse to publish a cache built across a concurrent edit.
                        # The caller's uncached path still supplies the current read.
                        raise OSError(f"run changed during index read: {source}")
                    connection.execute(
                        "INSERT OR REPLACE INTO records "
                        "(name, stamp, activity, payload, picker, plan) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            source.stem,
                            encoded,
                            run_activity_seconds(record),
                            json.dumps(record, sort_keys=True, separators=(",", ":")),
                            json.dumps(picker_record(record), separators=(",", ":")),
                            row_plan(record),
                        ),
                    )
            if not reuse_documents:
                connection.executemany(
                    "DELETE FROM records WHERE name=?", [(name,) for name in stored]
                )
            conflict = None
            conflict_sql = (
                "SELECT r.name FROM records r JOIN aggregate_rows a ON a.run_id=r.name "
                "WHERE a.ordinal=(SELECT MAX(b.ordinal) FROM aggregate_rows b WHERE b.run_id=r.name) "
                "AND a.payload != r.payload"
            )
            if aggregate_changed:
                conflict = connection.execute(conflict_sql + " LIMIT 1").fetchone()
            else:
                for name in changed:
                    conflict = connection.execute(
                        conflict_sql + " AND r.name=? LIMIT 1", (name,)
                    ).fetchone()
                    if conflict:
                        break
            if conflict:
                source = aggregate.parent / "runs" / f"{conflict[0]}.json"
                raise LedgerError(
                    f"run {conflict[0]!r} differs between {aggregate} and {source}; "
                    "refusing to read conflicting history"
                )
            # The refreshed index carries the time it was published, so a later
            # reader forced back onto this index can report how old its rows are.
            if aggregate_changed or changed:
                connection.execute(
                    "INSERT OR REPLACE INTO metadata VALUES ('refreshed_at', ?)",
                    (str(time.time()),),
                )
            # Record what this read observed, so the next read reuses the stamps
            # rather than walking every document again. Written only when it
            # moved, so a read that changed nothing writes nothing.
            observed = (
                (_GENERATION_MEMBER, generation),
                (_RUNS_DIRECTORY_MEMBER, runs_stamp),
            )
            for member, value in observed:
                if value is not None and recorded.get(member) != value:
                    connection.execute(
                        "INSERT OR REPLACE INTO metadata VALUES (?, ?)",
                        (member, value),
                    )
            result = _decode_payload(
                connection,
                meta,
                headers_only=headers_only,
                picker_only=picker_only,
                **(
                    {"activity_since": activity_since}
                    if activity_since is not None
                    else {}
                ),
                **({"plan": plan} if plan is not None else {}),
            )
            _report_damaged_run_records(
                project, _indexed_damaged_paths(connection, project, root)
            )
            return result

    with contextlib.closing(sqlite3.connect(path, timeout=0.2)) as connection:
        try:
            result = update(connection)
        except sqlite3.OperationalError:
            raise
        except (sqlite3.DatabaseError, ValueError, KeyError, TypeError):
            # A corrupt index is a miss. Publish a complete rebuilt database by
            # atomic replacement; authoritative ledger files are never changed.
            descriptor, temporary = tempfile.mkstemp(dir=path.parent, suffix=".sqlite")
            os.close(descriptor)
            try:
                with contextlib.closing(sqlite3.connect(temporary)) as replacement:
                    result = update(replacement)
                os.replace(temporary, path)
            finally:
                Path(temporary).unlink(missing_ok=True)
    if reuse is not None:
        reuse[index_key] = (*result, damaged_run_records(project))
    return result


def _ledger_holds_content(project: str, root: str | Path | None) -> bool:
    """Whether a read of this ledger has anything an index could hold.

    Content is the aggregate file, or at least one run record in the directory
    beside it. Either source alone is enough: a project may split its runs into
    their own documents and carry no aggregate at all.

    A ``runs`` directory that exists and holds no record is not content. It is
    the state of a project that has been initialised and never run a worker,
    and indexing that emptiness publishes a cache file for a ledger nothing
    will refresh — the same artefact an absent ledger would leave.
    """
    aggregate = ledger_path(project, root)
    if aggregate.exists():
        return True
    return next((aggregate.parent / "runs").glob("*.json"), None) is not None


def indexed_headers(
    project: str, root: str | Path | None = None
) -> tuple[dict[str, Any], int]:
    """Read roster and history identities without decoding complete run payloads."""
    return load(project, root, headers_only=True)


def load_auxiliary(
    project: str, root: str | Path | None = None
) -> tuple[dict[str, Any], int]:
    """Read mutable state from its store, importing the aggregate only once."""
    from reckon import run_store

    result = []
    run_store._retrying(
        lambda store: result.append(
            store.auxiliary(project, lambda: _load_aggregate(project, root))
        )
    )
    return result[0]


def _write_auxiliary(
    project: str, data: Mapping[str, Any], expected_version: int
) -> int:
    from reckon import run_store

    result = []
    try:
        run_store._retrying(
            lambda store: result.append(
                store.write_auxiliary(project, data, expected_version)
            )
        )
    except _store.VersionConflict as exc:
        raise LedgerError(str(exc)) from exc
    return result[0]


def write_members(
    project: str,
    entries: Sequence[Mapping[str, Any]],
    expected_version: int,
    root: str | Path | None = None,
    *,
    allow_member_removal: bool = False,
) -> int:
    """Replace a version-paired roster without writing a committed path."""
    data, version = load_auxiliary(project, root)
    if version != expected_version:
        raise LedgerError(
            f"roster version changed: expected {expected_version}, found {version}"
        )
    dropped = dropped_member_ids(data["members"], entries)
    if dropped and not allow_member_removal:
        raise LedgerError(
            f"refusing to drop roster members {', '.join(dropped)}; pass allow_member_removal=True"
        )
    return _write_auxiliary(
        project,
        {
            "members": sorted(
                (dict(entry) for entry in entries),
                key=lambda entry: str(entry.get("id", "")),
            )
        },
        version,
    )


def _aggregate_headers(project: str, root: str | Path | None) -> tuple[dict, int]:
    """Read mutable collections without refreshing any run-file index.

    An unchanged aggregate can reuse its already separated header. Only the
    aggregate identity matters here; run documents cannot change its roster.
    """
    path = _run_index_path(project, root)
    if path.is_file():
        try:
            with contextlib.closing(
                sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
            ) as connection:
                meta = dict(connection.execute("SELECT name, payload FROM metadata"))
            if meta.get("stamp") == json.dumps(
                _file_identity(ledger_path(project, root))
            ):
                data = json.loads(meta["header"])
                data["runs"] = []
                return data, int(meta["version"])
        except (OSError, sqlite3.Error, ValueError, KeyError):
            pass
    data, version = load_aggregate(project, root)
    return {**data, "runs": []}, version


def _selected_rows(data: dict[str, Any], run_ids: set[str] | None) -> dict[str, Any]:
    """Narrow a loaded payload to the named run ids.

    A copy rather than an edit in place: a loaded payload may be the one the
    index region is holding for other readers, and a selection is one caller's
    question rather than a new answer about the project.
    """
    if run_ids is None:
        return data
    return {
        **data,
        "runs": [
            row
            for row in data["runs"]
            if isinstance(row, Mapping) and str(row.get("run_id") or "") in run_ids
        ],
    }


def _reader_row(row: Any) -> Any:
    """One run record as a ledger reader answers it.

    ``store_write`` records what happened at one promotion rather than what
    the run is, so the store has never held it and a store-backed read has
    never returned it. The projection is applied on the document path as
    well, so a reader's row does not gain a field merely because the cache
    that answered it was absent. The committed file keeps the field for the
    document readers that write, split and compare it.
    """
    if not isinstance(row, Mapping):
        return row
    return {name: value for name, value in row.items() if name != "store_write"}


def load(
    project: str,
    root: str | Path | None = None,
    picker_only: bool = False,
    *,
    use_index: bool = True,
    headers_only: bool = False,
    activity_since: float | None = None,
    plan: str | None = None,
    run_ids: Iterable[str] | None = None,
) -> tuple[dict[str, Any], int]:
    """Read history paired with its aggregate version and mutable projections.

    The returned version belongs to the committed aggregate and pairs with
    :func:`write`. ``auxiliary_version`` belongs to the projected roster and
    holds; mutations pair the state and version from :func:`load_auxiliary`
    with :func:`write_members` or the hold writer instead.

    A row is the record a reader answers, which is the record the store holds:
    the promotion's own ``store_write`` is not part of it, and the answer does
    not gain that field when a document rather than the store answers the
    read. ``use_index=False`` is the document read, verbatim, for the callers
    that import, split or compare what was committed.
    """
    data, aggregate_version = _load_file_history(
        project,
        root,
        picker_only,
        use_index=use_index,
        headers_only=headers_only,
        activity_since=activity_since,
        plan=plan,
        run_ids=run_ids,
    )
    from reckon import run_store

    stored_auxiliary = run_store.read_auxiliary(project)
    auxiliary, auxiliary_version = stored_auxiliary or (
        {"members": data["members"], "holds": data["holds"]},
        aggregate_version,
    )
    if use_index:
        data["runs"] = [_reader_row(row) for row in data["runs"]]
    return {
        **data,
        **auxiliary,
        "auxiliary_version": auxiliary_version,
    }, aggregate_version


def _load_file_history(
    project: str,
    root: str | Path | None = None,
    picker_only: bool = False,
    *,
    use_index: bool = True,
    headers_only: bool = False,
    activity_since: float | None = None,
    plan: str | None = None,
    run_ids: Iterable[str] | None = None,
) -> tuple[dict[str, Any], int]:
    """Read authoritative stored runs with selection and projection in SQL.

    ``plan`` and ``activity_since`` narrow the returned payloads before they
    are decoded, and ``run_ids`` names the rows outright: the store selects
    those identities by key and decodes nothing else, so a caller that already
    knows which runs it will look at pays for those rows rather than for the
    plan's whole history. ``headers_only`` reads identities, and
    ``picker_only`` reads the picker fields; neither materialises full run
    records. No stored read inspects per-run documents or refreshes their
    disposable indexes.

    ``plan`` uses :func:`row_plan`, including the durable implementation move
    and the node definition when a brief-carried row has no top-level plan.

    With no store, the file-backed index supplies migration compatibility,
    retaining its last complete snapshot when a refresh is temporarily refused.
    ``use_index=False`` explicitly reads the committed documents for import
    and comparison, independently of the store being checked or rebuilt.
    The public reader overlays the imported roster and holds separately.
    """
    selected = None if run_ids is None else {str(run_id) for run_id in run_ids}
    if use_index:
        from reckon import run_store

        fields = (
            ("run_id",) if headers_only else (_PICKER_FIELDS if picker_only else None)
        )
        stored = run_store.stored_run_rows(
            project,
            plan=plan,
            run_ids=sorted(selected) if selected is not None else None,
            fields=fields,
            activity_since=activity_since,
        )
        # The store answers a project's history once it holds a row for that
        # project. A store opened for the project's mutable state alone holds
        # none, and no reader unions the aggregate back in afterwards, so an
        # empty store must fall through to the committed ledger rather than
        # answer that history as though nothing had ever been promoted.
        if stored:
            data, version = _aggregate_headers(project, root)
            data["runs"] = sorted(stored, key=promotion_order_key)
            # A stored read does not decode the documents it answers from, so
            # the damage it reports is the damage in the documents the store
            # does not hold: those are the only copies of their own rows, and
            # a torn one among them would otherwise be invisibly missing.
            narrowed = bool(plan) or activity_since is not None or selected is not None
            held = {str(row.get("run_id")) for row in stored}
            if narrowed:
                held = {
                    str(row.get("run_id"))
                    for row in (
                        run_store.stored_run_rows(project, fields=("run_id",)) or ()
                    )
                }
            _report_damaged_run_records(
                project, _damaged_run_documents(project, root, held)
            )
            return data, version
    _report_damaged_run_records(project, ())
    if use_index and _ledger_holds_content(project, root):
        try:
            data, version = _indexed_data(
                project,
                root,
                headers_only=headers_only,
                picker_only=picker_only,
                **(
                    {"activity_since": activity_since}
                    if activity_since is not None
                    else {}
                ),
                **({"plan": plan} if plan else {}),
            )
            return _selected_rows(data, selected), version
        except (OSError, sqlite3.Error):
            # A disposable cache cannot make an otherwise readable ledger fail.
            stale = _last_good_index_data(
                project,
                root,
                headers_only=headers_only,
                picker_only=picker_only,
                **(
                    {"activity_since": activity_since}
                    if activity_since is not None
                    else {}
                ),
                **({"plan": plan} if plan else {}),
            )
            if stale is not None:
                data, version, age = stale
                data["index_age_seconds"] = round(age, 3)
                return _selected_rows(data, selected), version
    data, version = _load_aggregate(project, root)
    _merge_run_documents(project, root, data, refuse=True)
    if activity_since is not None:
        data["runs"] = _active_records(data["runs"], activity_since)
    if plan:
        data["runs"] = [row for row in data["runs"] if row_plan(row) == plan]
    data = _selected_rows(data, selected)
    if picker_only:
        data["runs"] = [
            picker_record(row) if isinstance(row, Mapping) else row
            for row in data["runs"]
        ]
    return data, version


def _damaged_run_documents(
    project: str, root: str | Path | None, held: Collection[str]
) -> tuple[Path, ...]:
    """The run documents outside the store that will not read as a run.

    A stored read answers history from rows the store already holds, so it
    decodes no document and would report no damage at all. The documents it
    never looks at are the ones whose run it does not hold, and each of those
    is the only copy of its own row: one that will not parse is a loss a reader
    must be told about rather than a redundant copy. The listing goes through
    :func:`os.scandir` and a held document is never opened, so a store that
    carries the project's history costs the directory walk and no decodes.
    """
    runs = ledger_path(project, root).parent / "runs"
    try:
        entries = list(os.scandir(runs))
    except OSError:
        return ()
    damaged: list[Path] = []
    for entry in entries:
        name = entry.name
        if not name.endswith(".json") or name.removesuffix(".json") in held:
            continue
        source = Path(entry.path)
        try:
            _read_run(source)
        except LedgerError:
            damaged.append(source)
    return tuple(damaged)


def promotion_order_key(record: Mapping[str, Any]) -> tuple[str, str]:
    """The position one row takes in the union :func:`load` returns.

    Completion order survives splitting records across either source, and run
    ids break ties so rows without a completion stamp still have one order.
    """
    return (
        str(record.get("completed_at") or record.get("run_id") or ""),
        str(record.get("run_id") or ""),
    )


def _run_files_written_since(
    project: str, root: str | Path | None, modified_since: float
) -> list[Path]:
    """The run documents whose own mtime is at or after ``modified_since``.

    The bound is the file's modification time rather than the instant in its
    name, because a run id is minted when the request is queued while the
    document is written when the run is promoted, so a long-queued run has an
    old id and a recent document. A file whose mtime cannot be read is treated
    as outside the bound: it is no more readable than an absent one.

    The listing goes through :func:`os.scandir` rather than :func:`_run_files`
    so each entry's metadata comes from the directory walk. A project's history
    is thousands of files on a shared filesystem, and a second path resolution
    per file is the difference between a bounded read that is cheap and one
    that pays most of the cost it exists to avoid.
    """
    runs = ledger_path(project, root).parent / "runs"
    kept: list[Path] = []
    try:
        entries = os.scandir(runs)
    except OSError:
        return kept
    with entries:
        for entry in entries:
            if not entry.name.endswith(".json"):
                continue
            try:
                if entry.stat().st_mtime < modified_since:
                    continue
            except OSError:
                continue
            kept.append(Path(entry.path))
    return sorted(kept)


def _merge_run_documents(
    project: str,
    root: str | Path | None,
    data: dict[str, Any],
    *,
    refuse: bool,
    modified_since: float | None = None,
) -> bool:
    """Fold the per-run documents into ``data['runs']``, in promotion order.

    A run that owns a file is held twice, once as an aggregate row and once as
    its own document. The union counts it once, so two copies must serialise
    alike; ``refuse`` controls whether disagreement with the aggregate stops
    the read. A damaged document is skipped and reported in either mode so
    healthy runs stay visible. A non-refusing caller also skips unreadable
    documents and keeps the aggregate's row when a document disagrees with it.

    Returns whether the union gained a row, so a caller whose documents changed
    nothing leaves the stored order alone.

    ``modified_since`` is an epoch-seconds lower bound a caller that keeps only
    recent rows passes, so a document last written before it is skipped at the
    stat rather than read, parsed and copied. A run's document is written when
    its run is promoted, which is after the run was dispatched, so a document
    older than a dispatch horizon cannot hold a row dispatched inside it. Files
    that cannot be stat'd are skipped, which is the same outcome the unreadable
    document would reach through :func:`_read_run`.
    """
    path = ledger_path(project, root)
    by_id = {
        str(record["run_id"]): record
        for record in data["runs"]
        if isinstance(record, Mapping) and record.get("run_id")
    }
    added = False
    sources = (
        _run_files(project, root)
        if modified_since is None
        else _run_files_written_since(project, root, modified_since)
    )
    for source in sources:
        try:
            record = _read_run(source)
        except LedgerError as exc:
            if refuse and not isinstance(exc, DamagedRunRecordError):
                raise
            _report_damaged_run_records(
                project, (*damaged_run_records(project), source)
            )
            continue
        run_id = record["run_id"]
        if run_id in by_id:
            if refuse and serialize_run(by_id[run_id]) != serialize_run(record):
                raise LedgerError(
                    f"run {run_id!r} differs between {path} and {source}; "
                    "refusing to read conflicting history"
                )
            # A non-refusing caller keeps the aggregate's own row: a document
            # that disagrees with it is the copy a later write failed to keep
            # identical, and the aggregate holds the revision it read.
            continue
        data["runs"].append(record)
        by_id[run_id] = record
        added = True
    if added:
        data["runs"].sort(key=promotion_order_key)
    return added


def run_rows_from_documents(
    project: str,
    root: str | Path | None = None,
    *,
    modified_since: float | None = None,
) -> list[dict[str, Any]]:
    """The rows the aggregate and the per-run documents hold, merged unrefused.

    This is :func:`load`'s union, ordering and run-id-against-file check with
    its refusals replaced by skips, for a caller that must answer from whatever
    is readable rather than fail outright — a screen that would otherwise drop
    a duty it cannot name. A per-run document that is absent, unreadable, or
    not the run it is named for contributes no row, and a document that
    disagrees with the aggregate's row leaves the aggregate's row standing. An
    aggregate that cannot be read at all contributes its rows to no one, and
    the documents are still read: they are what a run's own writer put there,
    and they are present whatever happened to the aggregate that copies them.

    ``modified_since`` is the lower bound on each document's own modification
    time that a caller keeping only recent rows passes; every document written
    before it is skipped at the stat, so a bounded read costs no read, parse or
    copy for the history it cannot use.
    """
    try:
        data, _version = _load_aggregate(project, root)
    except Exception:  # noqa: BLE001 — a damaged aggregate is not a lost read
        # Every way the aggregate can fail to read lands here, not just the
        # malformed-collection refusal: an envelope a conflict marker or a
        # truncated write has damaged raises the store's own error, which is no
        # more a reason to lose the documents than a malformed list is.
        data = {"members": [], "runs": [], "holds": []}
    _merge_run_documents(
        project, root, data, refuse=False, modified_since=modified_since
    )
    return list(data["runs"])


def history_version(data: Mapping[str, Any], aggregate_version: int) -> str:
    """A freshness key over the union :func:`load` returns.

    The aggregate envelope version advances only when the aggregate file is
    rewritten, while a promoted run lands in its own file beside it, so a
    reader keying freshness on that version alone cannot tell a newly appended
    run from an unchanged history. Folding the run ids the union already holds
    into the key moves it when a run is appended, without reading the files
    again; the aggregate version still contributes so a roster-only rewrite
    that leaves the run set alone is also visible.
    """
    run_ids = sorted(
        str(record.get("run_id"))
        for record in data.get("runs") or []
        if isinstance(record, Mapping) and record.get("run_id")
    )
    digest = hashlib.sha256("\n".join(run_ids).encode("utf-8")).hexdigest()
    return f"{aggregate_version}.{digest}"


def _roster_ids(entries: Any) -> set[str]:
    """The member ids a roster carries, ignoring rows that name none."""
    return {
        str(entry.get("id"))
        for entry in entries
        if isinstance(entry, Mapping) and entry.get("id")
    }


def _reader_members(project: str, fallback: Sequence[Any]) -> list[Any]:
    """The roster the same :func:`load` read would carry right now.

    A history read answers the store's imported roster when one exists and the
    aggregate's own otherwise. The roster guard must measure that roster rather
    than the aggregate's copy, which the store may have moved past: judging a
    projected payload against the stale copy would refuse a write that drops
    nothing. The store is read without importing into it, so a guard never
    creates a store as a side effect.
    """
    from reckon import run_store

    stored = run_store.read_auxiliary(project)
    return list(stored[0]["members"]) if stored else list(fallback)


def dropped_member_ids(stored: Any, incoming: Any) -> list[str]:
    """Member ids the stored roster holds that an incoming write leaves out.

    The comparison is by id rather than by count, because losing a member is
    the guarded fact: a write that drops one member while adding another keeps
    the count identical and still empties the roster of the id it dropped.
    """
    return sorted(_roster_ids(stored) - _roster_ids(incoming))


def _run_store_location() -> str:
    """The run store's path, named in a refusal as the recovery for a loss.

    Resolved lazily and imported inside the call so an ordinary ledger write
    carries no dependency on the store module; only a refusal that must name
    the recovery pays for it.
    """
    from reckon import run_store

    return str(run_store.store_path())


def _restore_run_files(
    snapshots: Sequence[tuple[Path, str]], project: str, root: str | Path | None
) -> None:
    """Put each captured revision back, undoing a partly applied rewrite.

    Called when a later part of the same :func:`write` call fails, so the
    project never holds a per-run file ahead of an aggregate row that was never
    written. The reader then finds the copies agreeing at the revision it read
    before, which is the state it can read, rather than a disagreement no
    reader may read.
    """
    for target, text in snapshots:
        with contextlib.suppress(OSError):
            _store.write_atomically(
                target, lambda handle, text=text: handle.write(text), fsync=False
            )
    if snapshots:
        _bump_generation(project)


def _keep_run_files_identical(
    project: str, rows: Sequence[Any], root: str | Path | None
) -> list[tuple[Path, str]]:
    """Rewrite a per-run file so it equals the aggregate row it copies.

    A completed run may be recorded in both the aggregate run list and its own
    file under ``runs/``, and :func:`load` refuses the whole project when the
    two serialisations disagree. A write that edited an aggregate row and left
    the file behind would therefore hand the caller a project its own reader
    cannot read, so every written row that already owns a file is re-encoded by
    :func:`serialize_run` here, keeping the two copies byte-identical.

    The caller runs this before the aggregate envelope is written, and applies
    it as a pair: a per-run file that cannot be rewritten raises here, while
    the aggregate still holds the revision it read, and any file this call did
    rewrite is put back first, so a failed write leaves the project readable
    at its prior revision rather than advanced in one copy and stale in the
    other. The caller restores the returned snapshots in turn if the envelope
    write that follows is refused.

    A row with no file is left alone: writing one is the layout move
    :func:`_split_project_runs` performs explicitly and commits, not a side
    effect an unrelated write should carry. The file already agreeing with the
    row is also left alone, so a write that changes no run still touches no run
    file. Each replaced file yields the revision it held, which is what
    :func:`_restore_run_files` puts back.
    """
    snapshots: list[tuple[Path, str]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        run_id = row.get("run_id")
        if not run_id or not _SAFE_ID.fullmatch(str(run_id)):
            continue
        target = run_path(project, str(run_id), root)
        encoded = serialize_run(row)
        try:
            if not (target.exists() or target.is_symlink()):
                continue
            prior = target.read_text(encoding="utf-8")
            if prior == encoded:
                continue
            write_run_file(project, row, root, fsync=False, mode=None)
        except OSError as exc:
            _restore_run_files(snapshots, project, root)
            raise LedgerError(
                f"cannot keep run {run_id!r} readable for {project!r}: "
                f"{target} could not be made identical to its ledger row, so "
                f"the write was abandoned at the revision the ledger already "
                f"held: {exc}"
            ) from exc
        snapshots.append((target, prior))
    return snapshots


def ledger_lock_path(project: str) -> Path:
    """The lock file one project's ledger write serialises on.

    It lives outside the repository, under the config home's ``locks/``
    directory, so serialising a write never adds a file to the tree it is
    writing and never collides with a project's own tracked content. The
    project name is folded into the filename with a digest of the full name so
    two projects whose names sanitise alike cannot share one lock.

    Named here rather than inline in :func:`_ledger_write_lock` because the
    path is operator-visible: a stuck writer is diagnosed by looking at the
    lock it holds, and a test asserts the write creates nothing inside the
    repository.
    """
    from reckon.crew.runs import crew_home

    readable = re.sub(r"[^A-Za-z0-9._-]+", "-", project).strip("-.") or "project"
    digest = hashlib.sha256(project.encode("utf-8")).hexdigest()[:16]
    return crew_home() / "locks" / f"ledger-write-{readable[:48]}-{digest}.lock"


@contextlib.contextmanager
def _ledger_write_lock(project: str):
    """Serialise one project's whole ledger write across processes.

    A ledger write is a read-modify-write across more than one file: it reads
    the aggregate at a version, rewrites the per-run files that must follow
    their rows, then writes the aggregate under that version. Without mutual
    exclusion two writers prepared from the same revision interleave — one
    rewrites a run file, the other writes the file and commits, and the first
    then fails its version check and puts back the copy it captured *before*
    the winner wrote, replacing a committed row with a stale one. The reader
    then refuses the whole project, which is the disagreement the ordering of
    these writes exists to prevent. Holding an exclusive lock across the whole
    cycle removes the interleaving rather than compensating for it: the loser
    is refused before it writes anything, and any restore it performs can only
    concern files it wrote itself.

    The lock excludes across nodes because it is taken through
    :func:`reckon.node_exclusive_lock.exclusive_lock`, whose POSIX record lock
    the file server holds for a holder on another node; ``flock`` alone is
    granted by the local kernel and would not. It is released when the handle
    closes, so a writer that dies mid-write cannot strand it.
    """
    with exclusive_lock(ledger_lock_path(project)):
        yield


def write(
    project: str,
    data: Mapping[str, Any],
    expected_version: int,
    root: str | Path | None = None,
    *,
    allow_member_removal: bool = False,
    commit: bool = False,
) -> int:
    """Write the ledger, returning the version it advanced to.

    The refusals, the read-modify-write order and the per-run rewrites are
    documented at :func:`_write_state`, which performs the write. This is the
    public entry point, and it withholds the set of files the write rewrote:
    a caller that must commit them alongside its own subject calls
    :func:`_write_state` directly.
    """
    version, _rewritten = _write_state(
        project,
        data,
        expected_version,
        root,
        allow_member_removal=allow_member_removal,
        commit=commit,
    )
    return version


def _write_state(
    project: str,
    data: Mapping[str, Any],
    expected_version: int,
    root: str | Path | None = None,
    *,
    allow_member_removal: bool = False,
    commit: bool = False,
) -> tuple[int, list[Path]]:
    """Write the ledger, refusing a stale expected version.

    Pairing every write with the version it read is what makes two concurrent
    orchestrators safe: the loser is told to re-read rather than silently
    overwriting a record it never saw.

    A write that leaves out a member id the roster the same read carries holds is
    refused
    unless ``allow_member_removal`` states that the removal is intended. This
    is what stops a write emptying a roster through a call meant for another
    purpose: the caller that genuinely retires a member passes the flag, so
    the removal is stated where it is performed rather than inferred later
    from an absence. An absent ledger has no members, so creating one from
    empty is unaffected. The roster compared against is the one :func:`load`
    would return now — the store's imported copy when one exists, the
    aggregate's own otherwise — so a payload read through :func:`load` is
    measured by the members it declares even though the aggregate keeps its
    own copies: a truncation cannot ride an aggregate write.

    A write that cannot bring every per-run file it must change into line with
    its aggregate row is abandoned, and the files it had already changed are
    put back, so a store that refuses one write (a read-only tree, a full
    disk) leaves the project readable at the revision it held rather than
    advanced in one copy and stale in the other.

    The whole read-modify-write is serialised across processes on a lock file
    of its own (:func:`ledger_lock_path`), so the version pairing is not the
    only thing standing between two writers: a writer prepared from a revision
    another has since committed is refused before it writes anything, and the
    files it puts back on a later failure are only ever the ones it wrote.

    The roster check answers to the version check rather than pre-empting it:
    a write prepared against a version the ledger has moved past is refused
    for that reason, and the caller's re-read then faces the guard on a
    current roster. Reporting a membership difference drawn from a stale view
    would aim the caller at the wrong remedy.

    A write that would take the aggregate's own run count below what that
    aggregate holds is refused, naming both counts. The count is the aggregate's
    own rows rather than the union :func:`load` returns: once a project's runs
    live in per-run files, a write of the aggregate's rows is a reduction of the
    union by construction and still the ordinary shape of an edit. A reduction
    of the aggregate's own rows is by construction a lost read rather than an
    edit — the shape that carried one project's ledger from 110 runs and 87
    members down to a single row in one promote commit. The run store keeps
    every promoted run independently of this file, so the refusal names it as
    the recovery. Like the roster check, this one answers to the version
    check: a write prepared against a version the ledger has moved past is
    refused for that reason, and the version conflict is what a concurrent
    writer must act on.

    A write that would fold into the aggregate a run already held as its own
    per-run file is refused, naming how many it would have folded. The two
    copies of a run are one record; an aggregate that also carries the rows
    under ``runs/`` is the export :func:`_split_project_runs` exists to undo, so
    a writer that read :func:`load`'s union and wrote it back would duplicate
    every promoted run in the aggregate and grow the tracked file without bound.
    The union is the reader's view, not a writer's input: a caller either passes
    the aggregate's own rows, or appends one new run through :func:`append_run`,
    which writes that run's file and nothing else.

    ``commit`` states at the call site that the caller is committing the roster
    change it is making: the retirement the write records is committed at once,
    under a subject naming the members it dropped, rather than waiting to ride
    whichever change touches the roster next. The commit is skipped when the
    roster already holds content that is not this write's to record, or when
    the roster's checkout cannot answer for it. The write is then left in the
    tree exactly as an unrequested write would be, and the next named commit
    refuses it on those same grounds, which is what a caller without a
    checkout to commit into would have seen anyway. A committed write drops at least
    one member: a write that changes nothing has nothing to commit, and says so
    rather than leaving an empty commit behind.

    The return is the version written plus every file this write changed: the
    aggregate envelope first, then each per-run file :func:`_keep_run_files_
    identical` re-encoded. A committing call stages the whole set under its one
    subject, so a row that still carries a retired key cannot be left rewritten
    in the tree for whichever session next notices it; a caller committing under
    a subject of its own — a hold transition — receives the same set back and
    stages it with its own.
    """
    path = ledger_path(project, root)
    # The lock spans the read, the version check, the per-run file writes and
    # the aggregate write, so two writers prepared from one revision cannot
    # interleave: the loser is refused before it writes anything, and a restore
    # it performs can only put back a file it wrote itself. Held across the
    # roster commit too, because that commit is the last step of the same write.
    with _ledger_write_lock(project):
        aggregate, _aggregate_version = _load_aggregate(project, root)
        # A history read projects the live mutable collections for consumers.
        # A run update preserves the aggregate's own copies instead of copying
        # that projection back into the file or judging it as a roster removal.
        projected_auxiliary = "auxiliary_version" in data
        declared_members = list(data.get("members", []))
        incoming_members = (
            list(aggregate["members"]) if projected_auxiliary else declared_members
        )
        incoming_holds = list(
            aggregate["holds"] if projected_auxiliary else data.get("holds", [])
        )
        incoming_runs = list(data.get("runs", []))
        stored, stored_version = _load_file_history(project, root)
        # The guard below measures the incoming rows against the aggregate's own
        # rows, never against the union load() returns: the union is the reader's
        # view, and the per-run files it folds in are rows this write must leave
        # where they are.
        current_view = expected_version == stored_version
        # The roster guard measures the members the caller declared against the
        # roster the same read carries: a projected payload's members are that
        # read's roster, and the aggregate's copy may be the one the store has
        # moved past.
        reference_members = (
            _reader_members(project, stored["members"])
            if projected_auxiliary
            else stored["members"]
        )
        dropped = (
            dropped_member_ids(reference_members, declared_members)
            if current_view
            else []
        )
        if dropped and not allow_member_removal:
            raise LedgerError(
                f"refusing to write the ledger for {project!r}: this write drops "
                f"roster member(s) {', '.join(dropped)} that the stored roster "
                f"holds, taking the member count from {len(reference_members)} to "
                f"{len(declared_members)}, which is how a roster empties itself "
                "without anyone asking; pass allow_member_removal=True when the "
                "removal is intended"
            )
        if current_view and len(incoming_runs) < len(aggregate["runs"]):
            raise LedgerError(
                f"refusing to write the ledger for {project!r}: this write takes "
                f"the committed run count from {len(aggregate['runs'])} to "
                f"{len(incoming_runs)}, and a promotion only ever appends, so a "
                f"reduction is by construction a lost read rather than an edit; "
                f"the run store at {_run_store_location()} holds every promoted "
                "run independently of this file and is the recovery for a ledger "
                "that has already lost rows"
            )
        folded = _folded_run_ids(incoming_runs, aggregate["runs"], project, root)
        if current_view and folded:
            raise LedgerError(
                f"refusing to write the ledger for {project!r}: this write would "
                f"fold {len(folded)} run row(s) already held as per-run files "
                f"into the aggregate ({', '.join(folded[:5])}"
                f"{', …' if len(folded) > 5 else ''}), which copies each of them "
                "into the tracked aggregate beside its own file; pass the "
                "aggregate's own rows, or append one new run with append_run, "
                "which writes only that run's file"
            )
        if commit and not dropped:
            raise LedgerError(
                f"nothing to commit for {project!r}: commit=True names the roster "
                "rows a write dropped, and this write dropped none"
            )
        if not current_view:
            # Refused here, under the lock and before any per-run file is
            # touched, rather than left to the envelope's own version check:
            # this writer returns its conflict having written nothing, so a
            # winner's committed rows cannot be overwritten by a copy this
            # writer captured before the winner wrote.
            raise LedgerError(
                f"ledger for {project!r} moved from version {expected_version} to "
                f"{stored_version} while this write was being prepared; "
                "re-read and retry"
            )
        obstruction = None
        if commit:
            try:
                obstruction = _roster_obstruction(
                    project, ", ".join(dropped), path, stored["members"]
                )
            except LedgerError as exc:
                obstruction = str(exc)
        payload = {
            "members": sorted(
                (dict(member) for member in incoming_members),
                key=lambda member: str(member.get("id", "")),
            ),
            "runs": list(data.get("runs", [])),
            "holds": incoming_holds,
        }
        # The per-run files are made consistent with the rows they copy before
        # the aggregate envelope advances, never after. If one of them cannot
        # be rewritten, the write is abandoned while the aggregate still holds
        # the revision it read, so the reader finds the two copies agreeing
        # rather than a row the file cannot follow. The reverse order left the
        # aggregate ahead of its files when a store refused a single write,
        # which is the disagreement load() refuses the whole project for.
        snapshots = _keep_run_files_identical(project, payload["runs"], root)
        try:
            version = _store._write_json_envelope(
                path, project, LEDGER_SLUG, payload, expected_version
            )
        except _store.VersionConflict as exc:
            _restore_run_files(snapshots, project, root)
            raise LedgerError(
                f"ledger for {project!r} moved from version {exc.expected} to "
                f"{exc.current} while this write was being prepared; re-read and retry"
            ) from exc
        except Exception:
            # An envelope that could not be written leaves the aggregate at the
            # revision it read, so the files already brought forward must go back
            # with it; otherwise this write would hand the reader exactly the
            # disagreement the order above exists to avoid.
            _restore_run_files(snapshots, project, root)
            raise
        from reckon.crew import open_run_index

        _bump_generation(project)
        open_run_index.aggregate_written(
            project, payload["runs"], root, version=version
        )
        open_run_index.bootstrap_complete(project, root)
        rewritten = [path, *(target for target, _prior in snapshots)]
        if commit and obstruction is None:
            _commit_state_write(
                project,
                "chore(roster): retire " + ", ".join(dropped),
                (
                    "Commit the project roster immediately so this roster change "
                    "cannot ride an unrelated later change."
                ),
                rewritten,
                "roster",
            )
    return version, rewritten


# ── The roster ──────────────────────────────────────────────────────────────


def members(project: str, root: str | Path | None = None) -> list[dict[str, Any]]:
    """Return the project's team roster."""
    return load_auxiliary(project, root)[0]["members"]


def member(
    project: str, member_id: str, root: str | Path | None = None
) -> dict[str, Any] | None:
    """Return one roster member, or None when the project has no such member."""
    for entry in members(project, root):
        if str(entry.get("id")) == str(member_id):
            return entry
    return None


def _state_checkout(
    project: str, path: Path, what: str = "roster"
) -> tuple[Path, Path]:
    """Resolve the checkout and repository-relative path for one state file.

    ``what`` names the write in the refusal, because the same resolution
    serves the roster and the one-time run split, and an operator reading a
    refusal must be able to tell which write could not be committed. Every
    state file committed here resolves through this one implementation, so a
    second writer cannot drift into a different tree.
    """
    resolved_path = path.expanduser().resolve()
    discovery_root = resolved_path.parent
    while not discovery_root.exists() and discovery_root != discovery_root.parent:
        discovery_root = discovery_root.parent
    discovered = subprocess.run(
        [
            "git",
            "-C",
            str(discovery_root),
            "rev-parse",
            "--show-toplevel",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if discovered.returncode != 0:
        raise LedgerError(
            f"cannot commit {what} for {project!r}: {resolved_path} is not in a git checkout"
        )
    checkout = Path(discovered.stdout.strip()).resolve()
    try:
        relative_path = resolved_path.relative_to(checkout)
    except ValueError as exc:
        raise LedgerError(
            f"{what} for {project!r} resolved outside its git checkout: "
            f"{resolved_path} is not beneath {checkout}"
        ) from exc
    return checkout, relative_path


# The roster fields that carry a captured session: the resumable id a run
# reported, the model it was captured under, and the per-model map a member
# accumulates. A capture is written by whatever run last reported one rather
# than by an author registering a member, so these fields are not part of what
# a registration is a claim about.
_SESSION_CAPTURE_FIELDS = frozenset({"session_id", "session_model", "sessions"})


def _registration_content(member: Mapping[str, Any] | None) -> dict[str, Any]:
    """The part of a member row a registration owns, without its capture.

    Two rows with equal registration content are the same membership: a row
    that gained or refreshed a session is not a different member, and a row
    whose harness, role or identity moved. An absent row has no content, so it
    still differs from any row present.
    """
    return {
        key: value
        for key, value in (member or {}).items()
        if key not in _SESSION_CAPTURE_FIELDS
    }


def _roster_obstruction(
    project: str,
    member_id: str,
    path: Path,
    current_members: list[dict[str, Any]],
) -> str | None:
    """Describe roster content a named commit cannot claim, or None when clean.

    A commit names one change, so it can only be made while the roster holds
    nothing else unrecorded by a different author. The comparison is on member
    rows rather than on dirtiness alone: a roster rewritten with the rows it
    already held is not a write anyone would be publishing under someone
    else's subject.

    Content that is no member row at all — the hold history a budget check
    opens, a completed-run row — is the tool's own bookkeeping, so it obstructs
    nothing. Refusing on it made a dispatch that had just recorded a hold on its
    own backend unable to commit the session member it registered next, and left
    the idle reaper's removal uncommitted, so the registration that followed saw
    a removed row as another author's pending write. A member row whose only
    unrecorded difference is its captured session is the same bookkeeping for
    the same reason: the resumable id is written by whichever run reported one,
    not by an author registering a member, so it obstructs no named commit
    either — refusing on it made a capture that nobody had committed block the
    next registration until someone committed the roster by hand.

    Reporting the obstruction rather than raising lets a caller that is
    entitled to proceed without a commit, such as the idle reaper whose
    removal stands whether or not it can be recorded, leave the write in the
    tree exactly as an unrequested write would, and lets the next named commit
    refuse it on the same grounds.
    """
    checkout, relative_path = _state_checkout(project, path)
    status = subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--",
            str(relative_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if status.returncode != 0:
        raise LedgerError(
            f"cannot inspect the roster before committing {member_id!r}: "
            f"{status.stderr.strip() or status.stdout.strip()}"
        )
    if not status.stdout.strip():
        return None

    committed = subprocess.run(
        ["git", "-C", str(checkout), "show", f"HEAD:{relative_path.as_posix()}"],
        capture_output=True,
        text=True,
        check=False,
    )
    committed_members: list[dict[str, Any]] = []
    if committed.returncode == 0:
        try:
            payload = json.loads(committed.stdout)
            committed_members = list(payload.get("data", {}).get("members", []))
        except (AttributeError, TypeError, ValueError):
            committed_members = []

    current_by_id = {str(item.get("id")): item for item in current_members}
    committed_by_id = {str(item.get("id")): item for item in committed_members}
    changed_members = sorted(
        member
        for member in current_by_id.keys() | committed_by_id.keys()
        if _registration_content(current_by_id.get(member))
        != _registration_content(committed_by_id.get(member))
    )
    if changed_members:
        return "uncommitted member registration(s): " + ", ".join(changed_members)
    return None


def _refuse_dirty_roster_commit(
    project: str,
    member_id: str,
    path: Path,
    current_members: list[dict[str, Any]],
) -> None:
    """Refuse a candidate commit when the roster already carries another write."""
    obstruction = _roster_obstruction(project, member_id, path, current_members)
    if obstruction is None:
        return
    raise LedgerError(
        f"cannot commit roster registration {member_id!r}: {obstruction}; "
        "commit or discard that roster write before retrying"
    )


def _merge_in_progress(checkout: Path) -> bool:
    """Whether ``checkout`` has a merge it has not concluded.

    ``MERGE_HEAD`` exists exactly while a merge is unresolved, and it lives in
    the git directory — the per-worktree one where a linked worktree keeps it,
    which is why git resolves the path rather than the checkout's ``.git``
    entry being read here by hand.
    """
    probe = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "--git-path", "MERGE_HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0 or not probe.stdout.strip():
        return False
    merge_head = Path(probe.stdout.strip())
    if not merge_head.is_absolute():
        merge_head = checkout / merge_head
    return merge_head.exists()


def _state_checkout_paths(
    project: str, paths: Iterable[Path], what: str
) -> tuple[Path, list[Path]]:
    """Resolve a set of state files to one checkout and their relative paths.

    Every path must resolve to the same checkout, because the set shares one
    commit; a set spanning two checkouts is refused rather than split, so a
    caller that meant one commit learns its write cannot be one. Resolution
    runs for every path before any staging, so a refused set leaves nothing
    staged.
    """
    checkout: Path | None = None
    relatives: list[Path] = []
    for path in paths:
        resolved_checkout, relative = _state_checkout(project, path, what)
        if checkout is None:
            checkout = resolved_checkout
        elif resolved_checkout != checkout:
            raise LedgerError(
                f"{what} write for {project!r} spans two checkouts: "
                f"{relative} is in {resolved_checkout}, not {checkout}"
            )
        relatives.append(relative)
    if checkout is None:
        raise LedgerError(f"no {what} path given to commit")
    return checkout, relatives


def _commit_state_write(
    project: str,
    subject: str,
    body: str,
    path: Path | Iterable[Path],
    what: str = "state",
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Commit the requested state write(s) without sweeping other staged paths.

    ``path`` names one file, as most callers pass, or a set of files that must
    share one commit: a review run's promotion commits its ledger row and its
    review record together, so the record lands in the commit the promotion
    already makes rather than adding one. Every path must resolve to the same
    checkout, and a refused set leaves nothing staged.

    Both the add and the commit need the checkout's ``index.lock``, which a
    peer committing in the same checkout holds for a moment. Each runs through
    the merge's lock wait, so a transient hold is waited out rather than
    refusing the state write; a failure with no lock behind it, or a lock that
    outlasts the wait's attempts, raises as before, naming the lock in the
    second case. A lock the wait proves stale is cleared by it, and that
    clearing is stated on stderr with the lock and the age it stood for, so a
    lock that disappeared out from under a shared checkout is never one nobody
    accounted for. Returns the number of retries the wait made, so a caller that
    records a write which waited has the count.

    The commit is skipped while a merge is in progress: a commit made there
    would conclude the merge or fail on the conflicted index, and it is the
    session that owns the merge which decides what its commit carries. The
    write stays in the tree, exactly as a caller that asked for no commit
    would leave it, and the skip is stated on stderr.
    """
    if isinstance(path, (str, Path)):
        paths = [Path(path)]
    else:
        paths = [Path(item) for item in path]
    if not paths:
        raise LedgerError(f"no {what} path given to commit")
    checkout, relative_paths = _state_checkout_paths(project, paths, what)
    named = ", ".join(str(relative) for relative in relative_paths)

    if _merge_in_progress(checkout):
        print(
            f"merge in progress in {checkout}: leaving the {what} write at "
            f"{named} uncommitted",
            file=sys.stderr,
        )
        return 0

    from reckon.crew.merge import (  # deferred: the crew modules import this one
        DEFAULT_ATTEMPTS,
        _index_lock_held,
        _run_waiting_out_a_held_index_lock,
        note_stale_index_lock_removal,
    )

    relative_args = [str(relative) for relative in relative_paths]

    def stage(_attempt: int) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(checkout), "add", "--", *relative_args],
            capture_output=True,
            text=True,
            check=False,
        )

    staged, stage_retries = _run_waiting_out_a_held_index_lock(
        checkout, stage, sleep=sleep, on_stale_removed=note_stale_index_lock_removal
    )
    if staged.returncode != 0:
        if _index_lock_held(checkout):
            raise LedgerError(
                f"could not stage {what} write {named}: the checkout's "
                f"index.lock stayed held for {DEFAULT_ATTEMPTS} attempts"
            )
        raise LedgerError(
            f"could not stage {what} write {named}: "
            f"{staged.stderr.strip() or staged.stdout.strip()}"
        )

    def commit(_attempt: int) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "git",
                "-C",
                str(checkout),
                "commit",
                "--only",
                "-m",
                subject,
                "-m",
                body,
                "--",
                *relative_args,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    committed, commit_retries = _run_waiting_out_a_held_index_lock(
        checkout, commit, sleep=sleep, on_stale_removed=note_stale_index_lock_removal
    )
    if committed.returncode != 0:
        subprocess.run(
            ["git", "-C", str(checkout), "reset", "-q", "HEAD", "--", *relative_args],
            capture_output=True,
            text=True,
            check=False,
        )
        if _index_lock_held(checkout):
            raise LedgerError(
                f"could not commit {what} write {named}: the checkout's "
                f"index.lock stayed held for {DEFAULT_ATTEMPTS} attempts"
            )
        raise LedgerError(
            f"could not commit {what} write {named}: "
            f"{committed.stderr.strip() or committed.stdout.strip()}"
        )
    return stage_retries + commit_retries


def register_member(
    project: str,
    member_id: str,
    *,
    harness: str,
    role: str = "implement",
    session_id: str | None = None,
    root: str | Path | None = None,
    now: str | None = None,
    commit: bool = False,
) -> dict[str, Any]:
    """Add or update a roster member, returning the stored entry.

    A member registered with a null session is the normal case: the id it will
    reuse does not exist until its first run reports one, and observation
    persists it under the run's resolved agent configuration then. The
    ``commit`` argument is retained for callers; registration is a store-only
    transaction regardless of its value.
    """
    if not _SAFE_ID.fullmatch(str(member_id)):
        raise LedgerError(f"member id {member_id!r} must match {_SAFE_ID.pattern}")
    if not str(harness).strip():
        raise LedgerError("a member must name the harness it dispatches to")
    data, version = load_auxiliary(project, root)
    existing = next(
        (
            dict(item)
            for item in data["members"]
            if str(item.get("id")) == str(member_id)
        ),
        {},
    )
    entry = {
        "id": str(member_id),
        "harness": str(harness),
        "role": str(role),
        "session_id": str(session_id) if session_id else None,
        "session_model": (
            existing.get("session_model")
            if session_id and str(existing.get("session_id") or "") == str(session_id)
            else None
        ),
        "sessions": dict(existing.get("sessions") or {}),
        "created": next(
            (
                str(existing.get("created"))
                for existing in data["members"]
                if str(existing.get("id")) == str(member_id) and existing.get("created")
            ),
            (now or _utc_now())[:10],
        ),
    }
    data["members"] = [
        existing
        for existing in data["members"]
        if str(existing.get("id")) != str(member_id)
    ] + [entry]
    write_members(project, data["members"], version, root)
    return entry


def _complete_store_from_ledger(project: str, root: str | Path | None) -> None:
    """Import a project's committed history before its first stored row exists.

    Every reader answers from the store once it holds a row, so a store created
    by one append would answer that run's history as though the runs committed
    before it never existed: the aggregate and the run documents are the copies
    the store is built from, and a read no longer unions them. The import is
    therefore part of creating the project's first row rather than a repair a
    caller must remember, and it happens once per project — a store that already
    holds a row for the project is left exactly as it is, so an ordinary append
    still writes one row, and a project with nothing committed imports nothing.
    """
    from reckon import run_store

    if not _ledger_holds_content(project, root):
        return
    if run_store.stored_run_exists(project):
        return
    run_store.import_ledger(project, root=root)


def _index_append(project: str, record: Mapping[str, Any]) -> dict[str, Any]:
    """Record one run in the store, refusing when the store will not take it.

    The store is the durable authority for every promoted run, so a write it
    declines is a refusal and never a merely unhealthy index: an append that
    returned having written nothing would report a landed run that no store
    holds. The caller owns the run file and removes it before this refusal
    propagates, so neither store keeps the row.

    The store retries a locked database with a bounded backoff inside this one
    call, so a lock held by a concurrent promotion lasts milliseconds and the
    row it costs is written rather than lost. A lock outlasting that bound, and
    any other failure, is raised naming the store and the appropriate remedy.
    """
    from reckon import run_store

    try:
        run_store.append(project, dict(record))
    except Exception as exc:  # every store failure is a refusal
        if run_store._locked(exc):
            remedy = (
                "the store was locked past the wait bound "
                f"({run_store.INDEX_RETRY_SECONDS:g} s); promote the run again"
            )
        else:
            remedy = (
                "repair the store with `python scripts/import_runs_into_store.py "
                f"--project {project}` and promote the run again"
            )
        raise LedgerError(
            f"cannot record run {str(record.get('run_id'))!r} in the run store at "
            f"{_run_store_location()}: {type(exc).__name__}: {exc}. The run store "
            "is the durable authority for every promoted run, so this write is "
            "refused rather than leaving a run file whose row no store holds; "
            f"{remedy}"
        ) from exc
    return {"status": "written"}


def _git_stdout(checkout: Path, *args: str) -> str | None:
    """Run a git query in ``checkout``; ``None`` when git declines to answer."""
    done = subprocess.run(
        ["git", "-C", str(checkout), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout if done.returncode == 0 else None


def _history_is_truncated(checkout: Path) -> bool:
    """Whether this checkout holds a history git cannot answer a query from.

    A shallow, grafted or partial clone answers a path-history query only from
    the commits it carries, so a path whose commits fall outside a shallow
    boundary reads exactly like a path never recorded. Git can report that its
    own history is incomplete — ``rev-parse --is-shallow-repository`` for a
    shallow clone, a ``refs/replace`` ref or an ``info/grafts`` file for a
    grafted one, and a promisor remote (``extensions.partialClone`` or
    ``remote.<name>.promisor``) for a partial clone — and where it does, an
    empty log is evidence of a truncation, never of an absence.
    """
    shallow = _git_stdout(checkout, "rev-parse", "--is-shallow-repository")
    if shallow is not None and shallow.strip() == "true":
        return True
    replacements = _git_stdout(
        checkout, "for-each-ref", "--format=%(refname)", "refs/replace/"
    )
    if replacements is not None and replacements.strip():
        return True
    grafted = _git_stdout(checkout, "rev-parse", "--git-path", "info/grafts")
    if grafted:
        grafts = Path(grafted.strip())
        if not grafts.is_absolute():
            grafts = checkout / grafts
        if grafts.exists():
            return True
    partial = _git_stdout(
        checkout,
        "config",
        "--get-regexp",
        r"^(extensions\.partialclone|remote\..*\.promisor)$",
    )
    return bool(partial and partial.strip())


def _ledger_git_state(path: Path) -> str | None:
    """Distinguish a tracked, retired or never-recorded ledger path.

    HEAD and the index protect uncommitted deletions, including staged ones.
    A deletion committed on this branch retires the file; appends then write
    only the run store. An empty complete history permits a new project.
    Unavailable or truncated history answers ``None`` and keeps the refusal.
    """
    resolved = path.expanduser().resolve()
    discovery_root = resolved.parent
    while not discovery_root.exists() and discovery_root != discovery_root.parent:
        discovery_root = discovery_root.parent
    toplevel = subprocess.run(
        ["git", "-C", str(discovery_root), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if toplevel.returncode != 0:
        return None
    checkout = Path(toplevel.stdout.strip()).resolve()
    try:
        relative_path = resolved.relative_to(checkout)
    except ValueError:
        return None
    relative = relative_path.as_posix()
    if _history_is_truncated(checkout):
        return None
    logged = subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "log",
            "--all",
            "-1",
            "--format=%H",
            "--",
            relative_path.as_posix(),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if logged.returncode != 0:
        return None
    if not logged.stdout.strip():
        return "new"
    # A repository with no commits has no HEAD to query. Its complete empty
    # history already proves this path was never committed.
    head = _git_stdout(checkout, "ls-tree", "--name-only", "HEAD", "--", relative)
    index = _git_stdout(checkout, "ls-files", "--", relative)
    if head is None or index is None:
        return None
    if head.strip() or index.strip():
        return "tracked"
    removed = _git_stdout(
        checkout, "log", "-1", "--diff-filter=D", "--format=%H", "HEAD", "--", relative
    )
    return "retired" if removed and removed.strip() else None


def append_run(
    project: str,
    record: Mapping[str, Any],
    *,
    root: str | Path | None = None,
    allow_create: bool = False,
) -> dict[str, Any]:
    """Append one durable row, retaining run files until committed retirement.

    Existing target paths and top-level aggregate rows refuse duplicate ids.
    A byte scan avoids parsing the aggregate unless it contains this id; other
    run files are never opened. The caller owns the commit. Independent files
    need no retry queue.
    The returned ``version`` is None because no aggregate version is advanced.

    The store write is the authority and comes before the rebuildable
    projections, so a store that refuses this run takes the run file back and
    leaves neither store holding the row.

    An absent aggregate still needs the history guard: a tracked file missing
    from the working tree can hold unsplit history that needs recovery. A
    committed removal writes only the store and returns no ``commit_paths``;
    its ``path`` names the store. A path never tracked can accept a run without
    creating an aggregate; where git cannot answer, ``allow_create=True``
    explicitly permits initialisation.
    """
    run_id = str(record.get("run_id") or "")
    if not run_id:
        raise LedgerError("a run record must carry a run_id")
    ledger_root = _run_ledger_root(project, root)
    path = ledger_path(project, ledger_root)
    target = run_path(project, run_id, ledger_root)
    refusal = (
        f"run {run_id!r} already exists at {target}; promoting it twice "
        "would double-count its measurements"
    )
    if target.exists() or target.is_symlink():
        raise LedgerError(refusal)
    git_state = _ledger_git_state(path) if not path.exists() else "tracked"
    if not path.exists() and not allow_create and git_state not in {"new", "retired"}:
        raise LedgerError(
            f"refusing to promote run {run_id!r} for {project!r}: ledger file "
            f"{path} does not exist. The run store at {_run_store_location()} "
            "is the independent authority that holds every promoted run; "
            "recover the ledger or initialise a genuinely new project with "
            "allow_create=True."
        )
    try:
        aggregate_bytes = path.read_bytes()
    except FileNotFoundError:
        aggregate_bytes = b""
    if run_id.encode("utf-8") in aggregate_bytes:
        try:
            envelope = json.loads(aggregate_bytes)
            entries = envelope.get("data", {}).get("runs", [])
        except (ValueError, AttributeError) as exc:
            raise LedgerError(f"cannot check run {run_id!r} in {path}: {exc}") from exc
        if not isinstance(entries, list):
            raise LedgerError(
                f"cannot check run {run_id!r} in {path}: runs must be a list"
            )
        existing = next(
            (
                item
                for item in entries
                if isinstance(item, Mapping) and str(item.get("run_id")) == run_id
            ),
            None,
        )
        if existing is not None:
            raise LedgerError(
                f"run {run_id!r} is already in {path} "
                f"(completed {existing.get('completed_at')!r}); promoting it twice "
                "would double-count its measurements"
            )

    stored_record = dict(record)
    stored_record.pop("store_write", None)
    _complete_store_from_ledger(project, ledger_root)
    if git_state == "retired":
        store_outcome = _index_append(project, stored_record)
        from reckon.crew import open_run_index

        _bump_generation(project)
        open_run_index.record_written(project, stored_record, ledger_root)
        return {
            "path": _run_store_location(),
            "commit_paths": [],
            "version": None,
            "run": stored_record,
            "store": store_outcome,
        }
    encoded = serialize_run(stored_record)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with target.open("x", encoding="utf-8") as stream:
            stream.write(encoded)
    except FileExistsError as exc:
        raise LedgerError(refusal) from exc
    # The store write is the authority, so it goes before the rebuildable
    # projections: a store that refuses this run leaves neither the file nor a
    # projection row naming it for a reader to find and trust.
    try:
        store_outcome = _index_append(project, stored_record)
    except LedgerError:
        target.unlink(missing_ok=True)
        raise
    from reckon.crew import open_run_index

    _bump_generation(project)
    open_run_index.record_written(project, stored_record, ledger_root)
    _index_record_written_document(project, root, stored_record, target)
    return {
        "path": str(target),
        "version": None,
        "run": stored_record,
        "store": store_outcome,
    }


def _split_project_runs(project: str, docs: Path, *, dry_run: bool) -> dict[str, Any]:
    """Classify and then migrate one project's aggregate run rows.

    Every row is written by :func:`serialize_run`, so the file a split produces
    is the same file a promotion would have produced for that row. A project
    migrates only when each row with an existing file already matches; writing
    the others would leave two disagreeing copies of one run, which
    :func:`load` refuses to read at all. A differing file therefore stops the
    whole project, since the aggregate list must survive as the copy a reader
    can still union.
    """
    root = docs.parent
    path = ledger_path(project, root)
    entry: dict[str, Any] = {
        "rows": 0,
        "missing": 0,
        "identical": 0,
        "differing": 0,
        "differing_files": [],
        "written": 0,
        "commit": None,
        "skipped": None,
    }
    if not path.is_file():
        entry["skipped"] = f"no ledger at {path}"
        return entry
    data, version = _store._load_json_envelope(path)
    if "runs" not in data:
        entry["skipped"] = "the ledger holds no runs key"
        return entry
    rows = data["runs"]
    if not isinstance(rows, list):
        raise LedgerError(
            f"refusing to split {project!r}: runs in {path} must be a list, "
            "and a malformed collection is not an empty history"
        )
    entry["rows"] = len(rows)
    planned: list[tuple[Any, Path]] = []
    # Only the rows of the list are considered. A run file whose id no row
    # names is a promotion that landed while the aggregate still held older
    # rows; it is never opened, so it is neither counted nor disturbed.
    for row in rows:
        if not isinstance(row, Mapping) or not row.get("run_id"):
            raise LedgerError(
                f"refusing to split {project!r}: {path} holds a runs entry "
                "that is not an object with a run_id"
            )
        target = run_path(project, str(row["run_id"]), root)
        planned.append((row, target))
        if target.exists() or target.is_symlink():
            try:
                existing = target.read_text(encoding="utf-8")
            except OSError as exc:
                raise LedgerError(
                    f"cannot read run file {target} while splitting {project!r}: {exc}"
                ) from exc
            if existing == serialize_run(row):
                entry["identical"] += 1
            else:
                entry["differing"] += 1
                entry["differing_files"].append(str(target))
        else:
            entry["missing"] += 1
    if entry["differing"]:
        entry["stopped"] = (
            "a run file already present for a listed row differs from the "
            "serialiser's output for that row"
        )
        return entry
    if dry_run:
        return entry

    for row, target in planned:
        if target.exists() or target.is_symlink():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(serialize_run(row), encoding="utf-8")
        entry["written"] += 1
    if entry["written"]:
        _bump_generation(project)

    remaining = {key: value for key, value in data.items() if key != "runs"}
    try:
        _store._write_json_envelope(path, project, LEDGER_SLUG, remaining, version)
    except _store.VersionConflict as exc:
        raise LedgerError(
            f"the ledger for {project!r} moved from version {exc.expected} to "
            f"{exc.current} while the split was being prepared; re-read and retry"
        ) from exc

    checkout, relative_path = _state_checkout(project, path, "run split")
    commit_paths = [relative_path]
    for _row, target in planned:
        try:
            commit_paths.append(target.resolve().relative_to(checkout))
        except ValueError as exc:
            raise LedgerError(
                f"run file {target} resolved outside the checkout {checkout} "
                f"that owns {path}"
            ) from exc
    entry["commit"] = _commit_run_split(
        project, checkout, commit_paths, rows=entry["rows"]
    )
    return entry


def _commit_run_split(
    project: str, checkout: Path, commit_paths: list[Path], *, rows: int
) -> str:
    """Commit one project's split: the trimmed ledger plus the files it wrote.

    Only the named paths enter the commit, so a peer's staged work in the same
    checkout is not swept into a migration commit it never described.
    """
    names = [str(path) for path in commit_paths]
    staged = subprocess.run(
        ["git", "-C", str(checkout), "add", "--", *names],
        capture_output=True,
        text=True,
        check=False,
    )
    if staged.returncode != 0:
        raise LedgerError(
            f"could not stage the run split for {project!r}: "
            f"{staged.stderr.strip() or staged.stdout.strip()}"
        )
    subject = f"chore(ledger): split {project} runs into per-run files"
    body = (
        f"Write the {rows} aggregate run row(s) of {project!r} to "
        "runs/<run_id>.json through the one serialiser and drop the aggregate "
        "list, so every run has a single home and a reader no longer unions "
        "two copies of one history."
    )
    committed = subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "commit",
            "--only",
            "-m",
            subject,
            "-m",
            body,
            "--",
            *names,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if committed.returncode != 0:
        raise LedgerError(
            f"could not commit the run split for {project!r} in {checkout}: "
            f"{committed.stderr.strip() or committed.stdout.strip()}"
        )
    return (
        committed.stdout.strip().splitlines()[0]
        if committed.stdout.strip()
        else subject
    )


def split_runs(*, dry_run: bool = False) -> dict[str, Any]:
    """Move every mounted project's aggregate run rows into their own files.

    The one-time migration from the aggregate ``runs`` list to one file per
    run, over every project in the mount registry: a project whose ledger
    exists and holds a ``runs`` key — including an empty list — is migrated,
    and any other is reported as skipped. Each project is written and
    committed on its own, so one project's refusal never blocks another's.

    ``dry_run`` reports what each project would do and writes nothing, which
    is how an operator sees the differing files before a real migration
    refuses on them.
    """
    from reckon import flight

    try:
        docs_by_project = flight.mounted_project_docs()
    except flight.FlightConfigError as exc:
        raise LedgerError(
            f"cannot split runs without the mount registry: {exc}"
        ) from exc
    projects = {
        project: _split_project_runs(project, Path(docs), dry_run=dry_run)
        for project, docs in sorted(docs_by_project.items())
    }
    return {"dry_run": dry_run, "projects": projects}


def index_lag(
    project: str,
    root: str | Path | None = None,
) -> int | str:
    """Count run filenames absent from the index without rebuilding that index."""
    from reckon import run_store

    indexed = run_store.indexed_run_ids(project)
    if indexed is None:
        return "no index"
    paths = _run_files(project, _run_ledger_root(project, root))
    return len({path.stem for path in paths} - indexed)


def runs(
    project: str,
    root: str | Path | None = None,
    *,
    plan: str | None = None,
    since: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Return selected completed runs in promotion order.

    ``since`` is an inclusive completion-time boundary. Records without a
    usable completion timestamp cannot satisfy that filter. ``limit`` selects
    the most recently promoted matching records while preserving their stored
    order.

    Stored values are preserved, with catalogue-derived lane and model key
    added at read time. Use read_records for stamp-derived duration rather
    than the stored wall_seconds carried here.
    """
    records, _version = read_records(
        project,
        root,
        plan=plan,
        since=since,
        limit=limit,
        with_figures=False,
    )
    return records


def read_records(
    project: str,
    root: str | Path | None = None,
    *,
    plan: str | None = None,
    since: str | None = None,
    limit: int | None = None,
    with_figures: bool = True,
    activity_since: float | None = None,
    run_ids: Iterable[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Read selected completed runs and their ledger version once.

    ``with_figures`` adds the two questions a reader puts to a completed node:
    ``wall_seconds``, the span between that row's own ``dispatched_at`` and
    ``completed_at`` stamps, and ``width_at_start``, the number of runs whose
    own measured span covers the row's dispatch instant. The stored field
    carrying the first name is never passed through — on nearly half the ledger
    it is a different quantity from the span — so a row whose stored value
    disagrees reports the stamp-derived one, and a figure the stamps cannot
    support is ``None`` rather than zero. Width is counted over every committed
    row before the selection below narrows it, because how wide the fleet was at
    a dispatch instant is a property of that moment rather than of the rows
    being selected.

    Disabling figures preserves stored measurements in promotion order.
    Both paths add catalogue identity fields without rewriting committed rows.
    ``activity_since`` has :func:`load`'s epoch-seconds meaning. Stored reads
    select payloads by activity, plan and run id before decoding. Figures use a
    narrow timestamp projection across all plans to count width, so the selected
    rows retain the fleet-wide figure without decoding unrelated full records.

    ``run_ids`` is the row selection for a caller that already holds the ids it
    will look at, such as the landing audit reading the promoted runs of the
    sections it suspects: the store answers those identities by key, so the
    plan's other history is never decoded.
    """
    selected_plan = str(plan or "").strip()
    selected_ids = None if run_ids is None else {str(run_id) for run_id in run_ids}
    from reckon import run_store

    # The store answers a project's history once it holds a row for that
    # project. A store created for its mutable state alone holds none, and the
    # committed ledger is still the copy every row of that history came from,
    # so its existence cannot be what selects the fleet-wide figure population.
    stored = run_store.stored_run_exists(project)
    data, version = load(
        project,
        root,
        headers_only=with_figures and activity_since is None and not stored,
        **(
            {"activity_since": activity_since}
            if activity_since is not None and (stored or not with_figures)
            else {}
        ),
        **(
            {"plan": selected_plan}
            if selected_plan and (stored or not with_figures)
            else {}
        ),
        **(
            {"run_ids": sorted(selected_ids)}
            if selected_ids is not None and (stored or not with_figures)
            else {}
        ),
    )
    if with_figures:
        from reckon.crew import summary

        if stored:
            records = summary.run_rows(
                project,
                root=root,
                records=data["runs"],
                timestamp_population=run_store.stored_run_rows(
                    project,
                    fields=("dispatched_at", "completed_at"),
                ),
            )
        else:
            records = summary.run_rows(project, root=root)
    else:
        records = list(data["runs"])
    if activity_since is not None and with_figures:
        records = _active_records(records, activity_since)
    if selected_plan:
        records = [record for record in records if row_plan(record) == selected_plan]
    if selected_ids is not None:
        records = [
            record
            for record in records
            if str(record.get("run_id") or "") in selected_ids
        ]
    if since is not None:
        boundary = _parse_timestamp(since, "since")
        filtered: list[dict[str, Any]] = []
        for record in records:
            completed_at = record.get("completed_at")
            if not completed_at:
                continue
            try:
                completion = _parse_timestamp(completed_at, "completed_at")
            except LedgerError:
                continue
            if completion >= boundary:
                filtered.append(record)
        records = filtered
    if limit is not None:
        if isinstance(limit, bool) or limit < 1:
            raise LedgerError("record limit must be a positive integer")
        records = records[-limit:]
    return [normalize_identity(record) for record in records], version


def review_block(row: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The review block a row's readers should see, or ``None``.

    A row's recorded review fields state what a promotion believed when it
    landed, and that belief is itself evidence, so a misattributed row is never
    rewritten in place. It carries an appended ``review_correction`` beside
    them instead. Every reader of a row's review therefore reads through here:
    a corrected row reads as a run with no review, so it drops out of review
    totals and per-dimension medians rather than contributing another round's
    verdict. A row that carries no correction returns its recorded block, and
    a row that carries no block at all returns ``None`` either way, because an
    absent review is not a score of zero.
    """
    if row.get("review_correction"):
        return None
    block = row.get("review")
    return block if isinstance(block, Mapping) else None


def review_scores(
    records: Iterable[Mapping[str, Any]],
    *,
    plan: str | None = None,
    node: str | None = None,
    run_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return per-dimension scores from ledger rows that carry a review.

    Filters bind the row's own run attributes, so a question like "which
    dimension scored low on the work this plan produced" is answerable from
    the committed ledger alone rather than by reading files by hand. A row
    promoted without a review is omitted — an absent review is not a score of
    zero, and nothing here turns it into one: a reviewed run whose dimensions
    genuinely measure zero carries a block with ``total`` 0 and shows up in
    the result, an unreviewed run does not.
    """
    selected: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, Mapping):
            continue
        if plan is not None and row_plan(record) != str(plan):
            continue
        if node is not None and str(record.get("node") or "") != str(node):
            continue
        if run_id is not None and str(record.get("run_id") or "") != str(run_id):
            continue
        block = review_block(record)
        if not isinstance(block, Mapping):
            continue
        selected.append(
            {
                "run_id": str(record.get("run_id") or ""),
                "plan": row_plan(record),
                "node": str(record.get("node") or ""),
                "status": str(block.get("status") or "unparsed"),
                "scores": dict(block.get("scores") or {}),
                "absent": list(block.get("absent") or []),
                "total": block.get("total"),
            }
        )
    return selected


def _resume_stream_order(path: Path) -> tuple[int, str]:
    """Order numbered resume streams by turn rather than filename text."""
    match = re.fullmatch(r"resume-(\d+)\.jsonl", path.name)
    return (int(match.group(1)), path.name) if match else (sys.maxsize, path.name)


def _run_streams(run_id: str, streams_root: Path) -> list[Path]:
    """Return every surviving stream for one run in stable path order."""

    from reckon.crew import metering

    return metering.run_streams(streams_root / run_id / "stream.jsonl")


_EXPLICIT_ZONE = re.compile(r"(?:Z|[+-]\d{2}:?\d{2}(?::\d{2})?)$")


def _parsed_stamp(value: Any) -> datetime | None:
    """Parse one ledger stamp, reading a value without a zone as UTC.

    A value padded with whitespace or suffixed with a lowercase zone marker is
    not a stamp this ledger writes, so it is refused rather than read.
    """

    text = str(value)
    if not text or text != text.strip() or text.endswith("z"):
        return None
    return parse_utc(text)


def _zoned_stamp(value: Any) -> datetime | None:
    """Parse a stamp that must state its zone, refusing one that does not."""

    if not isinstance(value, str) or not value.strip():
        return None
    if value != value.strip() or not _EXPLICIT_ZONE.search(value):
        return None
    return parse_utc(value)


def _event_completion(paths: Iterable[Path]) -> str | None:
    """Return the newest aware event timestamp across surviving streams."""

    timestamps: list[tuple[datetime, str]] = []
    for path in paths:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if not isinstance(event, Mapping):
                    continue
                timestamp = event.get("timestamp")
                if not isinstance(timestamp, str) or not timestamp.strip():
                    continue
                parsed = _zoned_stamp(timestamp)
                if parsed is not None:
                    timestamps.append((parsed, timestamp))
    return max(timestamps, key=lambda item: item[0])[1] if timestamps else None


def _stream_completion(paths: list[Path]) -> tuple[str, str]:
    """Resolve completion from event timestamps, then the newest stream mtime."""

    event_time = _event_completion(paths)
    if event_time:
        return event_time, "terminal_event"
    newest = max(path.stat().st_mtime for path in paths)
    completed = (
        datetime.fromtimestamp(newest, tz=UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )
    return completed, "stream_mtime"


def _worker_seconds(dispatched_at: Any, completed_at: Any) -> int | None:
    """Return elapsed seconds, treating timestamps without an offset as UTC."""

    start = _parsed_stamp(dispatched_at)
    finish = _parsed_stamp(completed_at)
    if start is None or finish is None:
        return None
    return max(0, int((finish - start).total_seconds()))


def _persist_repaired_rows(
    project: str,
    aggregate: dict[str, Any],
    aggregate_version: int,
    repaired: Sequence[Mapping[str, Any]],
    changed_ids: set[str],
    root: str | Path | None,
) -> int:
    """Persist repaired rows where each is held, returning the aggregate version.

    Rows are decided from the union :func:`load` returns, so every run is
    measured, but only the aggregate's own rows may go back to the writer: an
    aggregate-held row is patched in place, and a row that owns a file under
    ``runs/`` is written through that file. Handing the whole history to
    :func:`write` would copy each per-run row into the tracked aggregate, which
    :func:`write` refuses.
    """
    held = {
        str(row["run_id"]): row
        for row in aggregate["runs"]
        if isinstance(row, Mapping) and row.get("run_id")
    }
    aggregate_changed = False
    for record in repaired:
        run_id = str(record.get("run_id") or "")
        if run_id not in changed_ids:
            continue
        home = held.get(run_id)
        if home is None:
            write_run_file(project, record, root)
            continue
        home.clear()
        home.update(record)
        aggregate_changed = True
    if not aggregate_changed:
        return aggregate_version
    return write(project, aggregate, aggregate_version, root)


def repair_completion(
    project: str,
    *,
    root: str | Path | None = None,
    write_changes: bool = False,
    streams_root: str | Path | None = None,
) -> dict[str, Any]:
    """Re-derive historical completion measurements from surviving streams.

    Reporting is the default.  Persistence requires ``write_changes=True``;
    records with no surviving stream are reported as unusable and never
    rewritten, because promotion time is not a worker completion measurement.
    """

    data, version = load(project, root)
    stream_base = (
        Path(streams_root)
        if streams_root is not None
        else _store._config_home() / "crew" / "runs"
    )
    repaired_runs: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    changes = 0
    unusable = 0
    unchanged = 0
    for raw_record in data["runs"]:
        record = dict(raw_record)
        run_id = str(record.get("run_id") or "")
        paths = _run_streams(run_id, stream_base)
        if not paths:
            unusable += 1
            rows.append(
                {
                    "run_id": run_id,
                    "action": "unusable",
                    "calibration_usable": False,
                    "completion_source": None,
                    "detail": "no surviving stream file; record left unchanged",
                }
            )
            repaired_runs.append(record)
            continue

        completed_at, source = _stream_completion(paths)
        seconds = _worker_seconds(record.get("dispatched_at"), completed_at)
        replacement = {
            "completed_at": completed_at,
            "completed_at_source": source,
            "worker_seconds": seconds,
        }
        changed_fields = {
            field: {"before": record.get(field), "after": value}
            for field, value in replacement.items()
            if record.get(field) != value
        }
        action = "updated" if changed_fields else "unchanged"
        if changed_fields:
            changes += 1
            record.update(replacement)
        else:
            unchanged += 1
        rows.append(
            {
                "run_id": run_id,
                "action": action,
                "calibration_usable": True,
                "completion_source": source,
                "completed_at": completed_at,
                "worker_seconds": seconds,
                "changed_fields": changed_fields,
                "stream_files": [str(path) for path in paths],
            }
        )
        repaired_runs.append(record)

    new_version = version
    written = False
    if write_changes and changes:
        aggregate, aggregate_version = _load_aggregate(project, root)
        new_version = _persist_repaired_rows(
            project,
            aggregate,
            aggregate_version,
            repaired_runs,
            {str(row["run_id"]) for row in rows if row["action"] == "updated"},
            root,
        )
        written = True
    return {
        "project": project,
        "path": str(ledger_path(project, root)),
        "write_requested": bool(write_changes),
        "written": written,
        "version_before": version,
        "version_after": new_version,
        "records": len(rows),
        "updated": changes,
        "unchanged": unchanged,
        "unusable": unusable,
        "rows": rows,
    }


# ── Budget holds ────────────────────────────────────────────────────────────


def _parse_timestamp(value: Any, label: str) -> datetime:
    """Parse one labelled ledger timestamp as an aware instant.

    Retained rather than routed through ``reckon._timestamps.parse_utc``: this
    returns the moment in the zone the stamp was written in, and the shared
    parser normalises every zone to UTC, which would change the value a stamp
    carrying an offset of its own resolves to.
    """
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise LedgerError(f"{label} {value!r} is not ISO-8601") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _parse_utc(value: Any) -> datetime:
    """Parse one hold-check timestamp and normalise it to an aware instant."""
    return _parse_timestamp(value, "hold check time")


def _hold_id(
    backend: str, checked_at: str, existing: Iterable[Mapping[str, Any]]
) -> str:
    """Return a readable id that remains unique within one ledger."""
    safe_backend = re.sub(r"[^A-Za-z0-9._-]+", "-", backend).strip("-") or "backend"
    stamp = re.sub(r"[^0-9]", "", checked_at)
    base = f"hold-{safe_backend}-{stamp}"
    used = {str(item.get("hold_id") or "") for item in existing}
    if base not in used:
        return base
    suffix = 2
    while f"{base}-{suffix}" in used:
        suffix += 1
    return f"{base}-{suffix}"


def record_hold_checks(
    project: str,
    checks: Iterable[Mapping[str, Any]],
    *,
    checked_at: str,
    root: str | Path | None = None,
    attempts: int = 12,
) -> dict[str, Any]:
    """Open, deduplicate or close budget holds from one pre-flight.

    At most one hold is open per backend. Rechecking a backend while it remains
    held therefore preserves one record for the continuous hold window. The
    first later clear check closes that record and measures actual wall-clock
    elapsed time; the reported reset remains separate because a scheduled
    resumption can fire early or late.

    Mutations replace only the store's hold rows and advance its version in
    the same transaction; no committed file or git index is touched.
    """
    moment = _parse_utc(checked_at)
    prepared = [dict(check) for check in checks]
    last: LedgerError | None = None
    for _attempt in range(max(1, attempts)):
        data, version = load_auxiliary(project, root)
        history = [dict(item) for item in data["holds"]]
        changed = False
        outcomes: list[dict[str, Any]] = []
        for check in prepared:
            backend = str(check.get("backend") or "").strip()
            if not backend:
                raise LedgerError("a hold check must name its backend")
            open_hold = next(
                (
                    item
                    for item in reversed(history)
                    if str(item.get("backend") or "") == backend
                    and not item.get("closed_at")
                ),
                None,
            )
            if bool(check.get("held")):
                if open_hold is not None:
                    outcomes.append({"action": "unchanged", "hold": dict(open_hold)})
                    continue
                state = check.get("state") or {}
                record = {
                    "hold_id": _hold_id(backend, checked_at, history),
                    "backend": backend,
                    "purpose": str(check.get("purpose") or "dispatch"),
                    "opened_at": checked_at,
                    "closed_at": None,
                    "held_seconds": None,
                    "utilisation_pct": state.get("utilisation_pct"),
                    "resets_at": state.get("resets_at"),
                    "effective_ceiling_pct": check.get("effective_ceiling_pct"),
                    "reason": str(check.get("reason") or ""),
                    "closed_by_purpose": None,
                    "resumption_fired": False,
                }
                history.append(record)
                outcomes.append({"action": "opened", "hold": dict(record)})
                changed = True
                continue
            if open_hold is None:
                continue
            opened = _parse_utc(open_hold.get("opened_at"))
            open_hold["closed_at"] = checked_at
            open_hold["held_seconds"] = max(0, int((moment - opened).total_seconds()))
            open_hold["closed_by_purpose"] = str(check.get("purpose") or "dispatch")
            open_hold["resumption_fired"] = bool(check.get("resumption_fired"))
            outcomes.append({"action": "closed", "hold": dict(open_hold)})
            changed = True

        if not changed:
            return {
                "path": str(_run_store_location()),
                "version": version,
                "outcomes": outcomes,
            }
        try:
            new_version = _write_auxiliary(project, {"holds": history}, version)
        except LedgerError as exc:
            last = exc
            _retry_backoff(_attempt)
            continue
        return {
            "path": str(_run_store_location()),
            "version": new_version,
            "outcomes": outcomes,
        }
    raise LedgerError(
        f"store for {project!r} changed on every hold-check attempt — {last}"
        if last
        else f"store for {project!r} could not record its hold check"
    )


def holds(project: str, root: str | Path | None = None) -> list[dict[str, Any]]:
    """Return every budget hold, in opening order."""
    return load_auxiliary(project, root)[0]["holds"]


# ── Measured effort ─────────────────────────────────────────────────────────


def declared_efforts(project: str, root: str | Path | None = None) -> dict[str, str]:
    """Map each live plan slug to the effort letter it declares.

    Read from the plans themselves rather than stored beside the runs, so the
    claim and the measurement cannot drift apart: re-sizing a plan changes what
    the next report compares against, with no second copy to update.
    """
    from reckon import _plan_html
    from reckon._store import _docs_dir_for_project
    from reckon.resources import iter_resources

    docs_dir = _docs_dir_for_project(project, root)
    if docs_dir is None:
        return {}
    efforts: dict[str, str] = {}
    for resource in iter_resources(
        docs_dir, project, include_archived=False, ignore_invalid=True
    ):
        if resource.type != "plan":
            continue
        effort = str(_plan_html.parse_meta(resource.path).get("effort") or "").strip()
        if effort:
            efforts[resource.slug] = effort
    return efforts


def _minutes(seconds: Any) -> float | None:
    try:
        return round(float(seconds) / 60.0, 1)
    except (TypeError, ValueError):
        return None


def effort_report(
    project: str,
    *,
    root: str | Path | None = None,
    declared: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Report measured worker-time per plan against that plan's declared effort.

    Effort is otherwise an asserted letter with no external referent. This makes
    it falsifiable by putting the measurement beside the claim and showing the
    spread, which is the quantity a single mean hides. Weighting and the unit
    migration belong to ``effort-calibration``; this only reports what was
    measured.
    """
    if declared is None:
        declared = declared_efforts(project, root)
    letters = {str(k): str(v) for k, v in declared.items()}
    by_plan: dict[str, dict[str, Any]] = {}
    excluded_scope_changed = 0
    excluded_stalled = 0
    excluded_unusable_completion = 0
    for record in runs(project, root):
        plan = row_plan(record)
        row = by_plan.setdefault(
            plan,
            {
                "plan": plan,
                "declared_effort": letters.get(plan, ""),
                "runs": 0,
                "excluded_scope_changed": 0,
                "excluded_stalled": 0,
                "excluded_unusable_completion": 0,
                "excluded_contaminated": 0,
                "measured_minutes": 0.0,
                "durations": [],
            },
        )
        exclusion = measurement_exclusion_reason(record)
        if exclusion:
            row[f"excluded_{exclusion}"] += 1
            if exclusion == "scope_changed":
                excluded_scope_changed += 1
            elif exclusion == "stalled":
                excluded_stalled += 1
            else:
                excluded_unusable_completion += 1
            continue
        minutes = _minutes(record.get("worker_seconds"))
        if minutes is None:
            continue
        row["runs"] += 1
        row["durations"].append(minutes)

    plans = []
    for plan in sorted(by_plan):
        row = by_plan.pop(plan)
        durations = sorted(row.pop("durations"))
        row["measured_minutes"] = round(sum(durations), 1)
        row["mean_minutes"] = (
            round(sum(durations) / len(durations), 1) if durations else None
        )
        row["min_minutes"] = durations[0] if durations else None
        row["max_minutes"] = durations[-1] if durations else None
        row["spread_minutes"] = (
            round(durations[-1] - durations[0], 1) if durations else None
        )
        plans.append(row)

    by_effort: dict[str, dict[str, Any]] = {}
    for row in plans:
        letter = row["declared_effort"] or "unknown"
        bucket = by_effort.setdefault(
            letter,
            {"effort": letter, "plans": 0, "runs": 0, "minutes": [], "means": []},
        )
        bucket["plans"] += 1
        bucket["runs"] += row["runs"]
        if row["mean_minutes"] is not None:
            bucket["means"].append(row["mean_minutes"])
        if row["min_minutes"] is not None:
            bucket["minutes"].extend([row["min_minutes"], row["max_minutes"]])
    buckets = []
    for letter in sorted(by_effort):
        bucket = by_effort[letter]
        minutes = sorted(bucket.pop("minutes"))
        means = bucket.pop("means")
        bucket["mean_minutes"] = round(sum(means) / len(means), 1) if means else None
        bucket["spread_minutes"] = (
            round(minutes[-1] - minutes[0], 1) if minutes else None
        )
        buckets.append(bucket)

    return {
        "plans": plans,
        "by_effort": buckets,
        "excluded": {
            "scope_changed": excluded_scope_changed,
            "stalled": excluded_stalled,
            "unusable_completion": excluded_unusable_completion,
        },
        "excluded_scope_changed": excluded_scope_changed,
        "excluded_stalled": excluded_stalled,
        "excluded_unusable_completion": excluded_unusable_completion,
        "note": (
            "A run whose scope was widened mid-flight measures neither the "
            "estimate nor the worker, a stalled run measures idle wall time, "
            "and a run completed at promotion time has no surviving stream "
            "boundary. All are excluded from the "
            "measured columns and counted separately."
        ),
    }


def summary(
    project: str,
    *,
    root: str | Path | None = None,
    declared: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Summarise runs and holds without mixing their measurements."""
    data, version = load(project, root)
    records = data["runs"]
    hold_records = data["holds"]
    gates: dict[str, dict[str, int]] = {"live": {}, "shadow": {}}
    worker_gate = {
        "passed": 0,
        "work_rejected": 0,
        "pass_rate": None,
        "excluded": dict.fromkeys(FAILURE_CLASSIFICATIONS[1:], 0),
        "unclassified": 0,
    }
    suite_deltas = {"clean": 0, "refused": 0, "waived": 0, "unchanged": 0}
    run_kinds = {"live": 0, "shadow": 0}
    for record in records:
        lineage = record.get("lineage")
        kind = (
            "shadow"
            if isinstance(lineage, Mapping) and lineage.get("kind") == "shadow"
            else "live"
        )
        run_kinds[kind] += 1
        verdict = str(record.get("gate") or "unknown")
        gates[kind][verdict] = gates[kind].get(verdict, 0) + 1
        suite_delta = record.get("suite_delta")
        if kind == "live" and isinstance(suite_delta, Mapping):
            status = str(suite_delta.get("status") or "")
            if status in SUITE_DELTA_OUTCOMES:
                suite_deltas[status] = suite_deltas.get(status, 0) + 1
        if kind != "live":
            continue
        if verdict == "passed":
            worker_gate["passed"] += 1
        elif verdict == "failed":
            classification = str(record.get("failure_classification") or "")
            if classification == "work-rejected":
                worker_gate["work_rejected"] += 1
            elif classification in worker_gate["excluded"]:
                worker_gate["excluded"][classification] += 1
            else:
                worker_gate["unclassified"] += 1
    denominator = worker_gate["passed"] + worker_gate["work_rejected"]
    worker_gate["pass_rate"] = (
        round(worker_gate["passed"] / denominator, 4) if denominator else None
    )
    for classification, count in worker_gate["excluded"].items():
        worker_gate[f"excluded_{classification.replace('-', '_')}"] = count
    sessions = sum(
        1
        for entry in data["members"]
        if entry.get("session_id") or entry.get("sessions")
    )
    from reckon.crew.runs import list_live

    suite_deltas["refused"] += sum(
        1
        for pointer in list_live(project=project)
        if isinstance(pointer.get("suite_delta_refusal"), Mapping)
    )
    return {
        "version": version,
        "path": str(ledger_path(project, root)),
        "members": len(data["members"]),
        "members_with_session": sessions,
        "runs": len(records),
        "run_kinds": run_kinds,
        "holds": len(hold_records),
        "open_holds": sum(1 for record in hold_records if not record.get("closed_at")),
        "total_held_seconds": sum(
            int(record.get("held_seconds") or 0) for record in hold_records
        ),
        "gates": {kind: dict(sorted(counts.items())) for kind, counts in gates.items()},
        "worker_gate": worker_gate,
        "suite_deltas": suite_deltas,
        "plans": sorted({row_plan(record) for record in records}),
        "effort": effort_report(project, root=root, declared=declared),
    }


# The run-record composition family was moved out of this module into its own
# concern module. Every name below is re-exported so a caller that does not
# move keeps importing it from here; that module imports its shared constants
# and helpers back from this one at its end, so the re-export sits last here,
# after every definition it reads is bound.

from reckon.run_record import (  # noqa: E402, F401
    _RESOLVED_FLIGHT_CACHE,
    OUTSIDE_SCOPE_PATHS,
    RETIRED_OUTSIDE_SCOPE_PATHS,
    _clone_report,
    _flight_layer_key,
    _label_unmetered_cost,
    _resolved_flight_config,
    backend_budget_group,
    build_record,
    duration_measurement_state,
    is_subscription_backend,
    is_unmetered_backend,
    measured_throughput,
    measurement_exclusion_reason,
    normalize_outside_scope_paths,
    per_run_budget,
    promoted_budget_fallback,
    promoted_pace_row,
    promoted_picker_selection,
    promoted_route_mode,
    underivable_duration,
    unmeasured_clone_report,
)


def session_rows(
    project: str, session: str | None = None, root: str | Path | None = None
) -> list[dict[str, Any]]:
    """Rows one dispatched session owns, selected from the live-run index.

    Promoted work leaves the live index before its section is accounted for, so
    this answers for a session's own runs from the projection the writers keep
    rather than by reading every finished run's document.
    """
    from reckon.crew import open_run_index

    with open_run_index.read_scope():
        return open_run_index.dispatched_rows(project, session, root)


def open_runs(project: str, root: str | Path | None = None) -> list[dict[str, Any]]:
    """Operational rows selected by the live and retained-run indexes."""
    from reckon.crew import open_run_index

    with open_run_index.read_scope():
        return open_run_index.read_rows(project, root)


def open_run_ids(project: str, root: str | Path | None = None) -> set[str]:
    """Promoted identities still named by open work, without reading history."""
    return {str(row["run_id"]) for row in open_runs(project, root)}


def load_open(
    project: str, root: str | Path | None = None
) -> tuple[dict[str, Any], int]:
    """The operational ledger projection, independent of finished history."""
    from reckon.crew import open_run_index

    return {"runs": open_runs(project, root)}, open_run_index.ledger_version(
        project, root
    )
