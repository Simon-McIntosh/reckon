"""Flight control — layered, schema-validated worker-routing configuration.

One surface tunes worker routing, gate strictness and worker fences for every
project, and the current prompt can always deviate from it. Four layers resolve
upward, each overriding the one below:

    shipped   reckon/schema/flight-defaults.yaml, in the wheel
    host      <config-home>/flight.yaml
    project   <repo>/docs/state/<project>/flight.yaml
    override  values supplied by the caller for this task

Merging is per-key and deep, so a project overriding one backend's model does
not restate the rest of that backend. Every resolved leaf carries the name of
the layer that supplied it: a value whose origin is invisible cannot be tuned,
and with defaults shipped as a real layer rather than as model field defaults,
"the shipped value" and "nobody set this" stay distinguishable.

A malformed layer raises :class:`FlightConfigError` naming the file, the key
path and the violated constraint. There is no silent fallback to defaults —
misconfigured routing that looks like it worked is worse than a stopped run.

Backend names, commands, model identifiers and effort levels are user data read
from a config file's values. Neither this module nor the schema enumerates any
of them.
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, MutableMapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from types import UnionType
from typing import Any, Union, get_args, get_origin

from reckon import capability, file_memo
from reckon._store import _config_home
from reckon._timestamps import parse_utc

# Layer names, lowest precedence first. The order is the merge order.
LAYER_ORDER = ("shipped", "host", "project", "override")

# The reckon-owned model catalogue is a layer in its own right, sitting between
# the shipped defaults and the host layer in precedence: a host, project or
# override value wins over it, and it wins over the shipped defaults. It is
# applied after every other layer has merged rather than folded into the loop,
# because its defining rule needs the merged result — it fills a key only for a
# backend another layer already defines, so a catalogue entry alone never
# creates a backend.
CATALOGUE_LAYER = "catalogue"

# The lane expansion synthesises keys of its own — ``lane``, ``model_key`` and
# ``derived_from`` — that no layer declares, so it names itself as their source
# layer rather than borrowing one. A copied key borrows the layer of the
# ``lanes.*`` key it was read from instead.
EXPANSION_LAYER = "expansion"

# Maps whose keys are user-chosen names rather than schema-fixed keys. Their
# entries are inlined objects whose identifier slot is the map key.
_KEYED_MAPS = ("backends", "roles", "lanes", "aliases")

_AUTH_PROBE_TIMEOUT_SECONDS = 10
_CATALOG_PROBE_TIMEOUT_SECONDS = 10
_ENVIRONMENT_REFERENCE = re.compile(r"\$\{([^{}]+)\}")

# The plan-review gate's mode. Its polarity is the opposite of the evidence
# gates' own gate key: an evidence gate ships strict and is relaxed by naming a
# weaker mode, while the plan-review gate ships advisory and is strengthened by
# naming ``enforce``. One key carrying both polarities would be read backwards
# by whoever configured the other, so the two are separate.
PLAN_REVIEW_GATE_KEY = "plan_review_gate"
PLAN_REVIEW_GATE_MODES = ("report", "enforce")
PLAN_REVIEW_GATE_DEFAULT = "report"

# Whether the admission service files the requests for a project's reviewed
# plans. The queue is what keeps a lane full after coordinators stop, so the
# service filling it is the shipped behaviour and a project opts out here rather
# than in. Reckon-owned for the same reason the plan-review gate's mode is: the
# provider-neutral schema describes how work is routed, not who fills a queue.
SERVICE_QUEUE_KEY = "service_queues_plans"
SERVICE_QUEUE_DEFAULT = True

# The keys reckon owns that the generated schema does not declare, held out of
# the schema check and validated by this module instead.
RECKON_OWNED_SCHEMA_KEYS = (PLAN_REVIEW_GATE_KEY, SERVICE_QUEUE_KEY)

# How far back a closed sprint still appears beside the open ones in a
# discovery or roadmap summary. A reader deciding what to pick up next wants the
# work that just finished next to the work that is still open, and no further
# back than that. Reckon-owned in the same sense as the plan-review gate: the
# provider-neutral schema names no such key, so the resolved config carries it
# and a layer may set it, while the schema check is shown a copy without it.
SPRINT_RECENT_DAYS_KEY = "sprint_recent_days"
DEFAULT_SPRINT_RECENT_DAYS = 14

# The MCP servers a project lets its workers start. Reckon-owned in the same
# sense as the recent-closed window above: no provider-neutral schema names it,
# so the resolved config carries it, a layer may set it, and the schema check is
# shown a copy without it. A launch reads it to seed the run home's harness
# whether the project's own ``.mcp.json`` servers start at all.
WORKER_MCP_SERVERS_KEY = "worker_mcp_servers"

# The named MCP sets a flight declares, each a list of servers, keyed by the
# name a plan section or a brief gives for its node. Reckon-owned in the same
# sense as the flat list above and stripped from the copy the provider-neutral
# schema validates, because a set is what a launch reads to decide which
# servers a worker may start.
MCP_SETS_KEY = "mcp_sets"
SHARED_MCP_SERVERS_KEY = "shared_mcp_servers"

# The per-project report store. A project persists a report item into a root it
# names itself. Reckon ships no default: a project that has not declared one
# persists nothing, which is the refusal its own caller reports rather than a
# path reckon invents.
REPORTS_KEY = "reports"
PERSIST_ROOT_KEY = "persist_root"
# Where a project's working reports wait after they are moved off the crew home.
# An item that is a symlink may be expired only when the folder it points to
# lies under this root, so a project that names none keeps every symlink it has.
STAGING_ROOT_KEY = "staging_root"
REPORTS_PATH_KEYS = (PERSIST_ROOT_KEY, STAGING_ROOT_KEY)

# The lanes a pick may reach only on the terms a policy states, keyed by lane
# name and read from the host layer and the project layer like any other key. A
# reserved lane is offered for a non-review node at the declared difficulty
# floor, or to a node that has already been attempted elsewhere, and only while
# the lane's own account window holds headroom: it is a lane the orchestrators
# run on, so a pick that reaches it spends the capacity they need. Reckon-owned
# in the same sense as the plan-review gate and the recent-closed window above:
# the provider-neutral schema names no such key, so the resolved config carries
# it, a layer may set it, and the schema check is shown a copy without it.
PICKER_RESERVED_LANES_KEY = "picker_reserved_lanes"
PICKER_RESERVED_LANE_FLOOR_KEY = "floor"
PICKER_RESERVED_LANE_ATTEMPTS_KEY = "or_after_attempts"
PICKER_RESERVED_LANE_CEILING_KEY = "window_ceiling"
# What one reserved lane admits when the declaration names no term of its own:
# the hardest declared tier only, a node that has already been attempted twice,
# and an account window below 60 per cent of its allowance, which leaves the
# rest of the lane to the orchestrators that share it.
DEFAULT_PICKER_RESERVED_LANE_FLOOR = {
    "reasoning": ("deep",),
    "verification": ("strict",),
    "risk": ("elevated", "critical"),
}
DEFAULT_PICKER_RESERVED_LANE_ATTEMPTS = 2
DEFAULT_PICKER_RESERVED_LANE_CEILING = 0.6

# The review tier thresholds. The shipped defaults layer carries both, so a
# resolved config always supplies them; the module constants are the fallback
# for a config assembled by hand — an in-process caller or a test — which
# should still resolve rather than fail on a key it never set.
REVIEW_KEY = "review"
REVIEW_TIERS_KEY = "tiers"
REVIEW_SUITE_KEY = "suite"
REVIEW_POPULATIONS_KEY = "populations"
DEFAULT_LIGHT_CHANGED_LINES = 50
DEFAULT_LIGHT_TIME_BUDGET = "10m"

# The reckon-owned keys inside the ``review`` block, each with the shape it must
# hold. The generated schema names none of them — they are not the
# provider-neutral budget surface — so both the cleaner that holds them out of
# the schema check and the layer validator read this one table rather than each
# spelling the same key beside a shape copied from its sibling. A key added here
# is set aside by the cleaner and checked by the validator in the same edit, so
# the two cannot drift.
REVIEW_OWNED_KEYS: dict[str, str] = {
    "plan_change_threshold": "unit_interval",
    "review_need_threshold": "unit_interval",
    "raw_report_retention_days": "non_negative_integer",
}
DEFAULT_PLAN_CHANGE_THRESHOLD = 0.30
DEFAULT_REVIEW_NEED_THRESHOLD = 0.5
DEFAULT_RAW_REPORT_RETENTION_DAYS = 30

# The size a promoted run's captured file is bounded to, in megabytes. The
# ``gc`` namespace is declared on the schema so a layer may set it and an
# undeclared namespace is refused, but the shipped defaults layer carries no
# ``gc`` block, so a resolved config that never set it falls back here.
GC_KEY = "gc"
GC_RUN_FILE_MAX_MB_KEY = "run_file_max_mb"
DEFAULT_RUN_FILE_MAX_MB = 256

# Fair-use weights: the share of the lane each project's queued work is meant
# to take. Declared per project under the ``queue`` namespace, defaulting to
# equal weight, which is the behaviour a configuration that omits them keeps.
QUEUE_KEY = "queue"
QUEUE_PROJECT_WEIGHTS_KEY = "project_weights"
DEFAULT_PROJECT_WEIGHT = 1.0

# How many requests one project may hold queued. Depth is a property of the
# project's plan rather than of the session that loaded it: a coordinator
# queues a plan's whole width in one pass, so the bound exists to stop a
# runaway loop rather than to ration a session's share. The ``queue``
# namespace is reckon-owned in the same sense as ``gc`` above: a layer may set
# it, and a resolved config that never did falls back here.
QUEUE_MAX_REQUESTS_KEY = "max_requests"
DEFAULT_QUEUE_MAX_REQUESTS = 500
QUEUE_REPICK_AFTER_SECONDS_KEY = "repick_after_seconds"
DEFAULT_QUEUE_REPICK_AFTER_SECONDS = 60
# How many failed launches in a row one queued request takes before it stops
# being re-queued and stays ``launch-failed`` with its last failure. A request
# that cannot launch — a brief no launcher can read, a command that is absent —
# would otherwise cycle through release, refusal and re-queue for ever.
QUEUE_LAUNCH_FAILURE_LIMIT_KEY = "launch_failure_limit"
DEFAULT_QUEUE_LAUNCH_FAILURE_LIMIT = 3
# The priority points at which a request counts as critical work and takes a
# freed slot ahead of waiting reviews of delivered runs. Below this level a
# delivered review still leads, because a finished run cannot land without it;
# at or above it the critical request is served first.
# Declared in the ``queue`` namespace so a project retunes it per its own work.
QUEUE_CRITICAL_PRIORITY_KEY = "critical_priority"
DEFAULT_QUEUE_CRITICAL_PRIORITY = 100

# How long a run whose launch step has left the scheduler may keep writing
# before it is read as a worker that ended without delivering. The bound is in
# hours because it is measured against a stream that has stopped: a run still
# thinking, or between two slow tool calls, must never be settled for it.
SETTLE_KEY = "settle"
SETTLE_QUIET_AFTER_HOURS_KEY = "quiet_after_hours"
DEFAULT_SETTLE_QUIET_AFTER_HOURS = 6.0
# The points one session may place on its unlaunched requests at once. A
# session spends the budget it is given, so the bound is declared here with the
# rest of the queue namespace rather than fixed in code. A layer that sets no
# budget leaves priority uncounted, which is the behaviour every install had
# before the budget existed; only a declared whole number of points bounds it.
QUEUE_PRIORITY_BUDGET_KEY = "priority_budget"

# How long one admission pass may spend launching before it ends and leaves the
# rest of the queue to the next pass. A pass that runs long holds every freed
# seat until it ends, so its budget is what bounds the wait between a seat
# freeing and the next request reaching it. Declared under the ``admission``
# namespace, which is reckon-owned in the same sense as ``queue`` above: a
# layer may set it, and a resolved config that never did falls back here.
ADMISSION_KEY = "admission"
ADMISSION_BUDGET_SECONDS_KEY = "pass_budget_seconds"
DEFAULT_ADMISSION_PASS_BUDGET_SECONDS = 60.0

# The unit each budget suffix is worth in seconds. A budget is written as an
# integer followed by one of these letters, and the reader converts it once so
# every caller measures the same run against the same number.
_BUDGET_UNITS = {"s": 1, "m": 60, "h": 3600}

# The refusal the strict check raises for a key the running schema does not
# declare. A load reports such a key instead, because one shared config is read
# by servers, producers and workers of several ages and the newest writer's key
# must not stop the oldest reader; the strict check is where the operator is
# told, and this is the wording a reader of either surface already knows a typo
# by.
UNKNOWN_KEY_CONSTRAINT = "Extra inputs are not permitted"


@dataclass(frozen=True)
class SuiteDeclaration:
    """A project's declared suite: the command it runs and its whole-run budget.

    ``command`` is an argument vector run from the checkout root; ``budget`` is
    the wall-clock ceiling, kept as the string the config wrote so a reader can
    echo the declaration back. :meth:`budget_seconds` is the ceiling as a
    number of seconds.
    """

    command: tuple[str, ...]
    budget: str

    def budget_seconds(self) -> int:
        """The budget as a whole number of seconds."""
        return int(self.budget[:-1]) * _BUDGET_UNITS[self.budget[-1]]


class FlightConfigError(Exception):
    """A flight config layer is malformed.

    Carries the three facts needed to fix it without guessing: which file, which
    key path inside that file, and which constraint the value broke.
    """

    def __init__(
        self,
        source: str | Path,
        key_path: str,
        constraint: str,
    ) -> None:
        self.source = str(source)
        self.key_path = key_path
        self.constraint = constraint
        location = f"{self.source}: {key_path}" if key_path else str(self.source)
        super().__init__(f"{location}: {constraint}")


@dataclass(frozen=True)
class LayerSource:
    """Where one resolution layer came from and whether it contributed."""

    name: str
    path: str | None
    present: bool


@dataclass
class ResolvedFlight:
    """A merged flight config plus the origin of every value in it.

    ``shadows`` names every higher-layer value that overrides a catalogue
    value, and is empty when no higher layer declares a key the catalogue
    carries. Each entry names the key, the backend and the file so a host
    layer can be emptied of catalogue keys and the report still shows which
    values were coming from where.

    ``unknown_keys`` names every key path, across every layer that
    contributed, that the running schema does not declare. A config is read by
    servers, producers and workers of several ages sharing one file, so the
    newest writer's key reaches an older reader; the path is reported rather
    than raised so that reader keeps working, and the layer is not carried
    beside it because the provenance of the keys around it already says whose
    it is.
    """

    config: dict[str, Any]
    provenance: dict[str, str]
    # Keyed the same way as ``provenance``, naming the ``lanes.*`` key each
    # copied entry key was read from. The expansion's synthesised keys have no
    # source key, so no record exists for them here.
    provenance_sources: dict[str, str] = field(default_factory=dict)
    layers: list[LayerSource] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    shadows: list[dict[str, str]] = field(default_factory=list)
    unknown_keys: list[str] = field(default_factory=list)

    def origin(self, key_path: str) -> str | None:
        """Return the layer that supplied ``key_path``, or None if unset."""
        return self.provenance.get(key_path)


class ResolvedConfig(dict[str, Any]):
    """Resolved values carrying compatibility warnings for runtime callers."""

    def __init__(self, values: Mapping[str, Any], *, warnings: Iterable[str] = ()):
        super().__init__(values)
        self.warnings = tuple(warnings)


# ── Paths ───────────────────────────────────────────────────────────────────


def shipped_defaults_path() -> Path:
    """Path to the defaults shipped inside the package."""
    return Path(__file__).resolve().parent / "schema" / "flight-defaults.yaml"


@cache
def _default_catalogue_path() -> Path:
    """The package-relative catalogue, resolved once and then reused.

    This module's own file does not move while the process runs, and a code
    change replaces the process from an image that carries its own catalogue
    beside the package, so one resolution per process is enough.
    """
    return (
        Path(__file__).resolve().parent.parent
        / "docs"
        / "state"
        / "reckon"
        / "model-catalogue.yaml"
    )


def model_catalogue_path() -> Path:
    """Path to the model catalogue, versioned data in the reckon checkout.

    The catalogue is data rather than code, so it lives under the repository's
    ``docs/state`` tree and is not shipped in the wheel. It is located from the
    running package's own file — the checkout root above the ``reckon`` package
    directory — rather than from the operator's home or a mount, so no other
    project's name enters the path and no foreign mount is consulted.
    ``RECKON_MODEL_CATALOGUE`` overrides the location for tests and unusual
    installs.

    A missing file means no catalogue layer, and the resolved values are then
    exactly what the host layer supplies; a wheel install, which carries no
    ``docs/``, resolves as it did before the catalogue existed.

    The package-relative default is resolved once per process. The environment
    override is still read on every call, so one set after the first call takes
    effect on the next.
    """
    override = os.environ.get("RECKON_MODEL_CATALOGUE")
    if override:
        return Path(override)
    return _default_catalogue_path()


# The operator-home files a dialect's harness reads at startup. reckon owns the
# vocabulary — no provider-neutral schema names a file a harness loads — so the
# declaration rides the resolved config as reckon-owned data rather than a
# LinkML slot: it ships in the shipped defaults beside the rest of the flight
# config, a backend's flight entry may replace its dialect's default, and the
# copy handed to the schema validator has it removed (see :func:`_schema_view`).
HARNESS_HOME_FILES = "harness_home_files"

# Operator-home files a dialect's harness reads that live beside the harness
# config directory rather than inside it. The carry above resolves its paths
# relative to the harness config directory and mirrors the relative path into
# the run home, so it cannot name a file in the home root without both reading
# and writing the home root. ``~/.claude.json`` is that shape: it holds the
# operator's user-scope MCP server declarations and sits in the home directory,
# and a fenced worker whose run home lacks it loses every ``mcp__`` tool. One
# seeder copies both tables — the config-dir files and these — so the carry
# stays single-mechanism.
HARNESS_HOME_ADJACENT_FILES = "harness_home_adjacent_files"


def shipped_harness_home_files() -> dict[str, list[dict[str, Any]]]:
    """Return the per-dialect declaration the shipped defaults carry.

    Read from the shipped layer alone rather than the merged config: the
    defaults are the fallback for a backend that declares no override, so the
    lookup is a dialect table, not a resolved routing value. A shipped file
    missing the section, or a dialect absent from it, returns nothing and seeds
    only the directory, which is exactly a harness that reads no operator file.
    """
    data = read_layer_file(shipped_defaults_path()) or {}
    declared = data.get(HARNESS_HOME_FILES)
    if not isinstance(declared, Mapping):
        return {}
    return {
        str(dialect): [dict(entry) for entry in entries]
        for dialect, entries in declared.items()
        if isinstance(entries, Iterable) and not isinstance(entries, (str, bytes))
    }


def harness_home_files(
    dialect_name: str, backend: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Return the operator-home files a dialect's harness reads at seed time.

    A backend's own ``harness_home_files`` entry replaces its dialect's shipped
    default outright — a lane that reads none declares an empty list — and a
    backend declaring none inherits the dialect default. Entries are copied so a
    caller cannot mutate the declaration it read, because the same declaration
    is reused for every launch of the dialect.
    """
    if isinstance(backend, Mapping):
        declared = backend.get(HARNESS_HOME_FILES)
        if isinstance(declared, Iterable) and not isinstance(declared, (str, bytes)):
            return [dict(entry) for entry in declared if isinstance(entry, Mapping)]
    shipped = shipped_harness_home_files()
    entries = shipped.get(dialect_name)
    if entries is None:
        # A wrapper speaking another harness's interface reads the same files:
        # resolve the interface it declares rather than leaving it unseeded and
        # silently losing the hooks and instruction files the harness needs.
        from reckon._backends import _DIALECTS

        dialect = _DIALECTS.get(dialect_name)
        interface = getattr(dialect, "home_interface", None)
        entries = shipped.get(interface) if interface else []
    return [dict(entry) for entry in entries]


def shipped_harness_home_adjacent_files() -> dict[str, list[dict[str, Any]]]:
    """Return the per-dialect declarations carried from the operator home root.

    Read from the shipped layer alone, exactly as
    :func:`shipped_harness_home_files` reads the config-dir table: a dialect
    absent here carries nothing from the home root, and a dialect absent from
    both seeds only its own directory.
    """
    data = read_layer_file(shipped_defaults_path()) or {}
    declared = data.get(HARNESS_HOME_ADJACENT_FILES)
    if not isinstance(declared, Mapping):
        return {}
    return {
        str(dialect): [dict(entry) for entry in entries]
        for dialect, entries in declared.items()
        if isinstance(entries, Iterable) and not isinstance(entries, (str, bytes))
    }


def harness_home_adjacent_files(dialect_name: str) -> list[dict[str, Any]]:
    """Return the operator-home-root files a dialect's harness reads.

    The source of each entry is the operator's home directory rather than the
    dialect's harness config directory; the destination is the same relative
    path under the run's harness home. The table is dialect-shipped and not
    per-backend: the file it names is harness state the harness itself writes,
    so a backend has nothing to override.
    """
    shipped = shipped_harness_home_adjacent_files()
    entries = shipped.get(dialect_name)
    if entries is None:
        from reckon._backends import _DIALECTS

        dialect = _DIALECTS.get(dialect_name)
        interface = getattr(dialect, "home_interface", None)
        entries = shipped.get(interface) if interface else []
    return [dict(entry) for entry in entries]


def _schema_view(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``data`` with reckon-owned keys removed for schema validation.

    The LinkML schema constrains the provider-neutral surface only, so the
    reckon-owned ``harness_home_files`` declarations — the config-dir table and
    the home-root table — are removed from the copy the model validates while
    the merge keeps them, so :func:`harness_home_files` can read a backend's
    override from the resolved config and :func:`harness_home_adjacent_files`
    can read the home-root table.
    :func:`_validate_harness_home_files` checks its shape separately.
    """
    cleaned = dict(data)
    cleaned.pop(HARNESS_HOME_FILES, None)
    cleaned.pop(HARNESS_HOME_ADJACENT_FILES, None)
    cleaned.pop(SPRINT_RECENT_DAYS_KEY, None)
    cleaned.pop(WORKER_MCP_SERVERS_KEY, None)
    cleaned.pop(MCP_SETS_KEY, None)
    cleaned.pop(SHARED_MCP_SERVERS_KEY, None)
    cleaned.pop(PICKER_RESERVED_LANES_KEY, None)
    cleaned.pop(REPORTS_KEY, None)
    cleaned.pop("landing", None)
    review = cleaned.get(REVIEW_KEY)
    if isinstance(review, Mapping):
        cleaned[REVIEW_KEY] = {
            key: value for key, value in review.items() if key not in REVIEW_OWNED_KEYS
        }
    backends = cleaned.get("backends")
    if isinstance(backends, Mapping):
        cleaned["backends"] = {
            name: (
                {
                    key: value
                    for key, value in entry.items()
                    if key != HARNESS_HOME_FILES
                }
                if isinstance(entry, Mapping)
                else entry
            )
            for name, entry in backends.items()
        }
    return cleaned


def _validate_harness_home_entries(
    declaration: Any, key_path: str, source: str | Path
) -> None:
    """Check one dialect's or one backend's entry list."""
    if not isinstance(declaration, Iterable) or isinstance(declaration, (str, bytes)):
        raise FlightConfigError(source, key_path, "must be a list of entries")
    for index, entry in enumerate(declaration):
        entry_path = f"{key_path}.{index}"
        if not isinstance(entry, Mapping):
            raise FlightConfigError(source, entry_path, "must be a mapping with a path")
        path = entry.get("path")
        if not isinstance(path, str) or not path:
            raise FlightConfigError(source, entry_path, "must name a non-empty path")
        keys = entry.get("keys")
        if keys is not None and (
            not isinstance(keys, Iterable)
            or isinstance(keys, (str, bytes))
            or not all(isinstance(key, str) for key in keys)
        ):
            raise FlightConfigError(
                source, f"{entry_path}.keys", "must be a list of strings"
            )


def _validate_harness_home_files(data: Mapping[str, Any], source: str | Path) -> None:
    """Schema-check the reckon-owned declaration because the model does not.

    Malformed data here is a configuration error the same way an unknown key is:
    an entry that is not a mapping, a missing or non-string path, or a ``keys``
    that is not a list of strings would otherwise seed nothing and look like a
    harness that reads no operator file. The shipped, top-level declaration is a
    dialect map; a backend's own is the entry list itself. The home-root table is
    a dialect map too, and is dialect-only.
    """
    for key in (HARNESS_HOME_FILES, HARNESS_HOME_ADJACENT_FILES):
        top = data.get(key)
        if top is None:
            continue
        if not isinstance(top, Mapping):
            raise FlightConfigError(source, key, "must be a dialect map")
        for dialect, entries in top.items():
            _validate_harness_home_entries(entries, f"{key}.{dialect}", source)
    for backend_name, backend in (data.get("backends") or {}).items():
        if isinstance(backend, Mapping) and HARNESS_HOME_FILES in backend:
            _validate_harness_home_entries(
                backend[HARNESS_HOME_FILES],
                f"backends.{backend_name}.{HARNESS_HOME_FILES}",
                source,
            )


def schema_source_path() -> Path:
    """Path to the LinkML source the committed artifacts derive from."""
    return Path(__file__).resolve().parent / "schema" / "flight.yaml"


def host_config_path() -> Path:
    """Path to this workstation's flight config.

    Honours RECKON_FLIGHT_CONFIG so a test or a one-off run can point at a
    different host layer without touching the real one.
    """
    env = os.environ.get("RECKON_FLIGHT_CONFIG")
    if env:
        return Path(env).expanduser()
    return _config_home() / "flight.yaml"


def project_config_path(project: str, checkout_path: str | Path | None = None) -> Path:
    """Path to a project's flight config inside its own checkout.

    ``checkout_path`` is the repo root containing ``docs/``; without it the
    project layer is resolved through the registered mount, matching how the
    rest of reckon reaches a project's state directory.
    """
    if checkout_path is not None:
        docs_root = Path(checkout_path).expanduser() / "docs"
    else:
        docs_root = _project_docs_root(project)
    return docs_root / "state" / project / "flight.yaml"


def mounted_project_docs(mounts_file: Path | None = None) -> dict[str, Path]:
    """Return every registered project's resolved docs directory.

    Mount registration is the host's repository-authority boundary.  Callers
    making a write decision need the lossless set, not the state-directory
    fallback used when an optional project flight layer is absent.  Invalid
    mount data therefore fails closed and names the offending entry.

    ``mounts_file`` names the registry to read.  Without it the configured path
    is resolved through the configuration home in force now; a caller that must
    read a registry regardless of a later home override passes the path it
    captured earlier, which is the path it read then, not the one now in force.

    The registry is fixed for as long as its bytes are: it is parsed and each
    entry's path resolved once per stat identity through the shared file memo,
    so a caller that asks for one project's docs root per unit of work — a
    producer tick asking once per reviewed plan — pays a stat per ask rather
    than a parse of the whole registry and a ``realpath`` per mount on each. A
    rewritten registry moves its identity and is read again on the next call,
    so the memo cannot hand back a project the registry no longer names or a
    path it now points elsewhere.
    """
    import json

    from reckon._store import _mounts_path

    if mounts_file is None:
        mounts_file = _mounts_path()

    def read() -> dict[str, Path]:
        if not mounts_file.is_file():
            return {}
        try:
            payload = json.loads(mounts_file.read_text())
        except (OSError, ValueError) as exc:
            raise FlightConfigError(
                mounts_file, "", "must contain a readable JSON object"
            ) from exc
        if not isinstance(payload, Mapping):
            raise FlightConfigError(mounts_file, "", "must contain a JSON object")
        entries = payload.get("mounts") if "mounts" in payload else payload
        if not isinstance(entries, Mapping):
            raise FlightConfigError(
                mounts_file, "mounts", "must be an object keyed by project"
            )

        resolved: dict[str, Path] = {}
        for project, entry in sorted(entries.items(), key=lambda item: str(item[0])):
            docs_path = entry
            if isinstance(entry, Mapping):
                docs_path = entry.get("docs") or entry.get("path")
            if not isinstance(docs_path, str) or not docs_path.strip():
                raise FlightConfigError(
                    mounts_file,
                    str(project),
                    "must name a docs directory with a string path",
                )
            resolved[str(project)] = Path(docs_path).expanduser().resolve()
        return resolved

    return file_memo.memoized("mounts_registry", mounts_file, read)


def _project_docs_root(project: str) -> Path:
    """Resolve a mounted project's docs directory, or its state symlink."""
    from reckon._store import _state_root

    try:
        entry = mounted_project_docs().get(project)
    except FlightConfigError:
        entry = None
    if entry is not None:
        return entry
    # No mount: the state root is symlinked into the repo, so its parent of the
    # project directory is the same docs/state tree the mount would have named.
    return _state_root().parent


# ── Loading and validation ──────────────────────────────────────────────────


def _require_yaml():
    """Import PyYAML, turning a missing runtime dependency into a clear error."""
    try:
        import yaml
    except ModuleNotFoundError as exc:  # pragma: no cover - packaging failure
        raise FlightConfigError(
            "<runtime>",
            "",
            "PyYAML is required to read flight configuration",
        ) from exc
    return yaml


def read_layer_file(path: str | Path) -> dict[str, Any]:
    """Parse one YAML layer, returning {} when the file does not exist.

    An absent layer is normal — most installs have no project layer. A file that
    exists but does not parse, or does not hold a mapping, is an error. Unchanged
    layers share one parse; callers get mutable copies outside a read-only
    region and the memo's read-only view inside one.
    """
    path = Path(path)

    def read() -> dict[str, Any]:
        yaml = _require_yaml()
        if not path.exists():
            return {}
        text = _read_text(path)
        raw = _load_yaml_unique_keys(text, path, yaml)
        if raw is None:
            return {}
        if not isinstance(raw, Mapping):
            raise FlightConfigError(
                path,
                "",
                f"must hold a mapping at the top level, found {type(raw).__name__}",
            )
        return dict(raw)

    return file_memo.memoized("flight_layer", path, read)


def _read_text(path: Path) -> str:
    try:
        return path.read_text()
    except OSError as exc:
        raise FlightConfigError(path, "", f"cannot be read — {exc}") from exc


def _load_yaml_unique_keys(raw: str, source: str | Path, yaml) -> Any:
    """Parse a layer, refusing any mapping that repeats a key within one scope.

    ``yaml.safe_load`` silently keeps the last of two identical mapping keys,
    which dropped an entire backend definition (its ``budget_check`` and a quiet
    time-budget change) in the measured incident. That collision cannot be seen
    after the fact — the parser has already discarded the earlier definition —
    so it is caught here, while the raw mapping is being constructed, and named
    with the key's dotted path through the file.
    """
    from yaml.nodes import MappingNode
    from yaml.resolver import BaseResolver

    node_paths: dict[int, str] = {}

    class _UniqueKeyLoader(yaml.SafeLoader):
        pass

    def _construct_mapping(loader: _UniqueKeyLoader, node, deep: bool = False):
        parent_path = node_paths.get(id(node), "")
        seen: set = set()
        result = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            key_str = str(key)
            key_path = f"{parent_path}.{key_str}" if parent_path else key_str
            if key in seen:
                raise FlightConfigError(
                    source,
                    key_path,
                    f"defines key '{key_str}' more than once; YAML keeps only "
                    "the last, silently dropping the earlier definition",
                )
            seen.add(key)
            if isinstance(value_node, MappingNode):
                node_paths[id(value_node)] = key_path
            result[key] = loader.construct_object(value_node, deep=deep)
        return result

    _UniqueKeyLoader.add_constructor(
        BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
    )
    try:
        return yaml.load(raw, Loader=_UniqueKeyLoader)
    except yaml.YAMLError as exc:
        raise FlightConfigError(source, "", f"not valid YAML — {exc}") from exc


def _inject_map_keys(data: Mapping[str, Any]) -> dict[str, Any]:
    """Copy ``data`` with each keyed-map entry carrying its key as ``name``.

    The schema models backends and roles as inlined objects identified by
    ``name``; on the wire the map key is that identifier, so it is supplied here
    rather than written twice in every config file. A lane's ``models`` is a
    keyed map nested inside the lane, and ``lanes`` itself is keyed too, so both
    carry the same identifier.
    """
    out = copy.deepcopy(dict(data))
    for map_name in _KEYED_MAPS:
        entries = out.get(map_name)
        if not isinstance(entries, Mapping):
            continue
        rebuilt: dict[str, Any] = {}
        for key, value in entries.items():
            entry_value = {} if value is None else value
            if isinstance(entry_value, Mapping):
                entry_value = {**entry_value, "name": key}
            rebuilt[key] = entry_value
        out[map_name] = rebuilt
    lanes = out.get("lanes")
    if isinstance(lanes, Mapping):
        for lane in lanes.values():
            if not isinstance(lane, Mapping):
                continue
            models = lane.get("models")
            if not isinstance(models, Mapping):
                continue
            rebuilt_models: dict[str, Any] = {}
            for key, value in models.items():
                model_value = {} if value is None else value
                if isinstance(model_value, Mapping):
                    model_value = {**model_value, "name": key}
                rebuilt_models[key] = model_value
            lane["models"] = rebuilt_models
    return out


def _ignore_removed_backend_keys(
    data: Mapping[str, Any], source: str | Path
) -> tuple[dict[str, Any], list[str]]:
    """Drop retired backend declarations while reporting each compatibility read."""
    migrated = copy.deepcopy(dict(data))
    warnings: list[str] = []
    backends = migrated.get("backends")
    if not isinstance(backends, Mapping):
        return migrated, warnings
    for name, settings in backends.items():
        if not isinstance(settings, dict) or "concurrency" not in settings:
            continue
        settings.pop("concurrency")
        warnings.append(
            f"{source}: backends.{name}.concurrency is retired and was ignored; "
            "the crew roster is the concurrency authority"
        )
    return migrated, warnings


def _validate_reports(data: Mapping[str, Any], source: str | Path) -> None:
    """Check the per-project report-store roots, which the schema omits.

    Each declared root is an absolute path: a relative one would resolve
    against whichever working directory happened to run the persist, so the
    same project would copy into two places. An unknown key is refused by name
    rather than silently ignored, and absence is legal — it is the refusal the
    caller raises when it needs the root.
    """
    if REPORTS_KEY not in data:
        return
    reports = data[REPORTS_KEY]
    if not isinstance(reports, Mapping):
        raise FlightConfigError(source, REPORTS_KEY, "must be a mapping")
    for key, value in reports.items():
        if key not in REPORTS_PATH_KEYS:
            raise FlightConfigError(
                source, f"{REPORTS_KEY}.{key}", UNKNOWN_KEY_CONSTRAINT
            )
        if not isinstance(value, str) or not value.strip():
            raise FlightConfigError(
                source,
                f"{REPORTS_KEY}.{key}",
                "must name a directory with a non-empty string path",
            )
        if not Path(value).expanduser().is_absolute():
            raise FlightConfigError(
                source,
                f"{REPORTS_KEY}.{key}",
                "must be an absolute path",
            )


def reports_setting(config: Mapping[str, Any] | None, key: str) -> str | None:
    """Return one declared report-store path, or None when the project has none.

    The caller that needs the path says so in its own refusal, naming the
    setting; a project that declares no root is not misconfigured, it just does
    not persist anything.
    """
    if key not in REPORTS_PATH_KEYS:
        raise ValueError(f"unknown reports setting {key!r}")
    reports = (config or {}).get(REPORTS_KEY)
    if not isinstance(reports, Mapping):
        return None
    value = reports.get(key)
    if not isinstance(value, str) or not value.strip():
        return None
    return value


def _validate_plan_review_gate(data: Mapping[str, Any], source: str | Path) -> None:
    """Check the plan-review gate mode, which the generated schema does not carry.

    The key is checked here rather than by adding a property to the LinkML source
    and regenerating the model from it: the generated artifact is not hand-edited,
    and the mode is a two-word enum whose default polarity already differs from
    the gate key the schema does carry. A value outside the declared modes is
    refused naming the file and the key, as any schema violation is.
    """
    if PLAN_REVIEW_GATE_KEY not in data:
        return
    value = data[PLAN_REVIEW_GATE_KEY]
    if value not in PLAN_REVIEW_GATE_MODES:
        raise FlightConfigError(
            source,
            PLAN_REVIEW_GATE_KEY,
            "must be one of " + ", ".join(PLAN_REVIEW_GATE_MODES),
        )


def _validate_service_queue(data: Mapping[str, Any], source: str | Path) -> None:
    """Check the reckon-owned queue-filling switch, which the schema omits.

    A string or a number would read as true by truthiness while meaning
    something else entirely, so anything but a boolean is refused by name.
    """
    if SERVICE_QUEUE_KEY not in data:
        return
    if not isinstance(data[SERVICE_QUEUE_KEY], bool):
        raise FlightConfigError(
            source,
            SERVICE_QUEUE_KEY,
            "must be true or false",
        )


def _validate_sprint_recent_days(data: Mapping[str, Any], source: str | Path) -> None:
    """Check the reckon-owned recent-closed window, which the schema omits.

    Absence is the shipped default; a present value must be a non-negative whole
    number of days, and anything else is refused by name, because a string or a
    negative window would silently drop or widen the column a reader trusts.
    """
    if SPRINT_RECENT_DAYS_KEY not in data:
        return
    value = data[SPRINT_RECENT_DAYS_KEY]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise FlightConfigError(
            source,
            SPRINT_RECENT_DAYS_KEY,
            "must be a non-negative whole number of days",
        )


def _validate_worker_mcp_servers(data: Mapping[str, Any], source: str | Path) -> None:
    """Check the reckon-owned worker MCP server list, which the schema omits.

    Absence is the shipped default — the project names no server, so its workers
    start none of the checkout's own. A present declaration must be a list of
    names: a bare string would be read as a server called after each of its
    characters, a mapping would seed its keys, and a list holding a non-string
    would seed a value the operator never wrote as a name. The shape check is
    the reader's, so the launch and the layer refuse a value the same way.
    """
    if WORKER_MCP_SERVERS_KEY not in data:
        return
    from reckon._worker_fence import (
        WorkerMcpServersError,
        _declared_worker_mcp_servers,
    )

    try:
        _declared_worker_mcp_servers(data)
    except WorkerMcpServersError as exc:
        raise FlightConfigError(source, WORKER_MCP_SERVERS_KEY, exc.constraint) from exc


def _validate_mcp_sets(data: Mapping[str, Any], source: str | Path) -> None:
    """Check the reckon-owned MCP set table, which the schema omits.

    Absence is the shipped default: a flight that declares no set has no name
    for a node to ask for. A present value must be a mapping from set name to a
    list of server names, checked by the reader the launch uses, so a malformed
    set is refused at the layer rather than seeding a worker with servers the
    flight never named.
    """
    if MCP_SETS_KEY not in data:
        return
    from reckon._worker_fence import WorkerMcpSetsError, _declared_mcp_sets

    try:
        _declared_mcp_sets(data)
    except WorkerMcpSetsError as exc:
        raise FlightConfigError(source, MCP_SETS_KEY, exc.constraint) from exc


def _validate_shared_mcp_servers(data: Mapping[str, Any], source: str | Path) -> None:
    """Check the servers a flight declares this node shares once.

    Absence is the shipped default: a flight that shares nothing starts a
    server per worker as it always did. A present value must be a mapping from
    server name to a declaration, and a declaration's ``command``, when given,
    is the argv the node runs, a non-empty list of strings.
    """
    if SHARED_MCP_SERVERS_KEY not in data:
        return
    from reckon._worker_fence import (
        WorkerMcpSharedError,
        _declared_shared_mcp_servers,
    )

    try:
        _declared_shared_mcp_servers(data)
    except WorkerMcpSharedError as exc:
        raise FlightConfigError(source, SHARED_MCP_SERVERS_KEY, exc.constraint) from exc


def _validate_picker_reserved_lanes(
    data: Mapping[str, Any], source: str | Path
) -> None:
    """Check the reserved-lane policies, which the generated schema omits.

    Each policy is read at the terms it states, so a value the picker cannot
    compare against is refused by name rather than left to read as a floor no
    node reaches: a requirement key outside the capability vocabulary, a value
    that key does not accept, an attempt count that is not a whole number, or a
    policy key the picker does not read. A lane declared with no policy at all
    is legal and takes every default.
    """
    if PICKER_RESERVED_LANES_KEY not in data:
        return
    from reckon.capability import REQUIREMENT_LEVELS

    lanes = data[PICKER_RESERVED_LANES_KEY]
    if not isinstance(lanes, Mapping) or not lanes:
        raise FlightConfigError(
            source,
            PICKER_RESERVED_LANES_KEY,
            "must be a mapping from lane name to admission policy",
        )
    accepted = {
        PICKER_RESERVED_LANE_FLOOR_KEY,
        PICKER_RESERVED_LANE_ATTEMPTS_KEY,
        PICKER_RESERVED_LANE_CEILING_KEY,
    }
    for lane, policy in lanes.items():
        key_path = f"{PICKER_RESERVED_LANES_KEY}.{lane}"
        if not isinstance(lane, str) or not lane.strip():
            raise FlightConfigError(
                source,
                PICKER_RESERVED_LANES_KEY,
                "lane names must be non-empty strings",
            )
        if policy is None:
            continue
        if not isinstance(policy, Mapping):
            raise FlightConfigError(source, key_path, "must be a mapping or null")
        unknown = sorted(set(policy) - accepted)
        if unknown:
            raise FlightConfigError(
                source,
                key_path,
                f"unknown keys {unknown!r}; accepted {sorted(accepted)!r}",
            )
        attempts = policy.get(PICKER_RESERVED_LANE_ATTEMPTS_KEY)
        if attempts is not None and (
            isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 1
        ):
            raise FlightConfigError(
                source,
                f"{key_path}.{PICKER_RESERVED_LANE_ATTEMPTS_KEY}",
                "must be a whole number of attempts of at least one",
            )
        ceiling = policy.get(PICKER_RESERVED_LANE_CEILING_KEY)
        if ceiling is not None and (
            isinstance(ceiling, bool)
            or not isinstance(ceiling, (int, float))
            or not 0 < ceiling <= 1
        ):
            raise FlightConfigError(
                source,
                f"{key_path}.{PICKER_RESERVED_LANE_CEILING_KEY}",
                "must be a fraction of the window above zero and at most one",
            )
        floor = policy.get(PICKER_RESERVED_LANE_FLOOR_KEY)
        if floor is None:
            continue
        if not isinstance(floor, Mapping) or not floor:
            raise FlightConfigError(
                source,
                f"{key_path}.{PICKER_RESERVED_LANE_FLOOR_KEY}",
                "must be a mapping from requirement key to accepted value or values",
            )
        for key, declared in floor.items():
            levels = REQUIREMENT_LEVELS.get(str(key))
            if levels is None:
                raise FlightConfigError(
                    source,
                    f"{key_path}.{PICKER_RESERVED_LANE_FLOOR_KEY}",
                    f"unknown requirement key {key!r}; accepted keys {sorted(REQUIREMENT_LEVELS)}",
                )
            values = declared if isinstance(declared, (list, tuple)) else [declared]
            if not values:
                raise FlightConfigError(
                    source,
                    f"{key_path}.{PICKER_RESERVED_LANE_FLOOR_KEY}",
                    f"{key!r} must name at least one accepted value",
                )
            for value in values:
                if value not in levels:
                    raise FlightConfigError(
                        source,
                        f"{key_path}.{PICKER_RESERVED_LANE_FLOOR_KEY}.{key}",
                        f"{value!r} is not an accepted value for {key!r}; "
                        f"accepted values {list(levels)!r}",
                    )


def reserved_lane_policies(
    config: Mapping[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """Return the reserved-lane policies a resolved config declares, filled out
    with the defaults for every term a declaration leaves out.

    A lane that is not listed is not reserved. One listed with no policy, or
    with only some of the terms, admits exactly what the missing terms first
    shipped as, so a host that reserves a lane and states only its window
    ceiling is not also stating a weaker floor by omission. A declared floor
    replaces the default floor rather than merging into it, because a floor is
    one conjunction of terms and a merge would silently keep a term the
    declaration left out. Each policy reads ``floor`` as a mapping from
    requirement key to the tuple of accepted values, ``or_after_attempts`` as a
    whole count and ``window_ceiling`` as a fraction of the account window. A
    config declaring no such key — an in-process caller or a hand-assembled test
    config — reserves nothing, which is how the policy is switched off.
    """
    from reckon.capability import REQUIREMENT_LEVELS

    declared = (config or {}).get(PICKER_RESERVED_LANES_KEY)
    if not isinstance(declared, Mapping):
        return {}
    policies: dict[str, dict[str, Any]] = {}
    for lane, raw_policy in declared.items():
        policy: Mapping[str, Any] = (
            raw_policy if isinstance(raw_policy, Mapping) else {}
        )
        declared_floor = policy.get(PICKER_RESERVED_LANE_FLOOR_KEY)
        floor: dict[str, tuple[str, ...]] = dict(DEFAULT_PICKER_RESERVED_LANE_FLOOR)
        if isinstance(declared_floor, Mapping):
            floor = {}
            for key, raw in declared_floor.items():
                if str(key) not in REQUIREMENT_LEVELS:
                    continue
                listed = raw if isinstance(raw, (list, tuple)) else [raw]
                floor[str(key)] = tuple(str(value) for value in listed)
        attempts = policy.get(PICKER_RESERVED_LANE_ATTEMPTS_KEY)
        ceiling = policy.get(PICKER_RESERVED_LANE_CEILING_KEY)
        policies[str(lane)] = {
            PICKER_RESERVED_LANE_FLOOR_KEY: floor,
            PICKER_RESERVED_LANE_ATTEMPTS_KEY: (
                attempts
                if isinstance(attempts, int) and not isinstance(attempts, bool)
                else DEFAULT_PICKER_RESERVED_LANE_ATTEMPTS
            ),
            PICKER_RESERVED_LANE_CEILING_KEY: (
                float(ceiling)
                if isinstance(ceiling, (int, float)) and not isinstance(ceiling, bool)
                else DEFAULT_PICKER_RESERVED_LANE_CEILING
            ),
        }
    return policies


def sprint_recent_days(config: Mapping[str, Any] | None) -> int:
    """Return the configured window, in days, for a recently closed sprint.

    Read from the resolved config so a host or project layer can retune it
    without a code change. A config declaring no such key — an in-process caller
    or a hand-assembled test config — falls back to the shipped default rather
    than failing, and a value of the wrong shape is treated the same way rather
    than widening the window.
    """
    value = (config or {}).get(SPRINT_RECENT_DAYS_KEY, DEFAULT_SPRINT_RECENT_DAYS)
    if isinstance(value, bool) and isinstance(value, int):
        return DEFAULT_SPRINT_RECENT_DAYS
    if not isinstance(value, int) or value < 0:
        return DEFAULT_SPRINT_RECENT_DAYS
    return value


def plan_review_gate_enforces(config: Mapping[str, Any] | None) -> bool:
    """Whether a resolved config selects the plan-review gate's enforced mode.

    Absence is the report-only default rather than a missing fact, because the
    shipped default layer names it and a config assembled by hand — a test, an
    in-process caller — should still report rather than refuse.
    """
    mode = (config or {}).get(PLAN_REVIEW_GATE_KEY) or PLAN_REVIEW_GATE_DEFAULT
    return str(mode) == "enforce"


def service_queues_plans(config: Mapping[str, Any] | None) -> bool:
    """Whether the admission service files requests for a project's plans.

    Absence is the shipped default rather than a missing fact, for the same
    reason the plan-review gate's mode is: a config assembled by hand should
    answer the shipped behaviour rather than the permissive one.
    """
    value = (config or {}).get(SERVICE_QUEUE_KEY)
    if value is None:
        return SERVICE_QUEUE_DEFAULT
    return bool(value)


def plan_review_change_threshold(config: Mapping[str, Any] | None) -> float:
    """The share of a unit's words an edit may change and stay covered.

    Read from the resolved config through the one review-key table, so a host
    or project layer can tighten the threshold without a code change. A config
    declaring no such key — an in-process caller or a hand-assembled test
    config — falls back to the shipped default rather than failing, and a value
    of the wrong shape is treated the same way rather than widening coverage.
    """
    return _review_unit_interval(
        config, "plan_change_threshold", DEFAULT_PLAN_CHANGE_THRESHOLD
    )


def review_need_threshold(config: Mapping[str, Any] | None) -> float:
    """The probability at which a change since a review owes a new one.

    The judged probability that a change could alter a verdict the review
    reached; at or above it a new review is owed. Read and defaulted exactly as
    :func:`plan_review_change_threshold` is.
    """
    return _review_unit_interval(
        config, "review_need_threshold", DEFAULT_REVIEW_NEED_THRESHOLD
    )


def _review_unit_interval(
    config: Mapping[str, Any] | None, key: str, default: float
) -> float:
    review = (config or {}).get(REVIEW_KEY)
    value = review.get(key, default) if isinstance(review, Mapping) else default
    if not _review_owned_key_shape_is_valid(REVIEW_OWNED_KEYS[key], value):
        return default
    return float(value)


def raw_report_retention_days(config: Mapping[str, Any] | None) -> int:
    """The days a plan review's raw report text is kept after the review.

    Read from the resolved config through the one review-key table, so a host
    or project layer can shorten or extend the retention without a code change.
    A config declaring no such key — an in-process caller or a hand-assembled
    test config — falls back to the shipped default rather than failing, and a
    value of the wrong shape is treated the same way rather than extending
    retention past what the caller asked for.
    """
    review = (config or {}).get(REVIEW_KEY)
    value = (
        review.get("raw_report_retention_days", DEFAULT_RAW_REPORT_RETENTION_DAYS)
        if isinstance(review, Mapping)
        else DEFAULT_RAW_REPORT_RETENTION_DAYS
    )
    if not _review_owned_key_shape_is_valid(
        REVIEW_OWNED_KEYS["raw_report_retention_days"], value
    ):
        return DEFAULT_RAW_REPORT_RETENTION_DAYS
    return int(value)


def run_file_max_mb(config: Mapping[str, Any] | None) -> int:
    """The size in megabytes a promoted run's captured file is bounded to.

    Read from the resolved config's ``gc`` namespace, so a host or project layer
    retunes the limit without a code change. A config declaring no such key — a
    hand-assembled test config, or a host that never set one — falls back to the
    shipped default rather than failing, and a value of the wrong shape is
    treated the same way rather than disabling the bound.
    """
    gc = (config or {}).get(GC_KEY)
    value = (
        gc.get(GC_RUN_FILE_MAX_MB_KEY, DEFAULT_RUN_FILE_MAX_MB)
        if isinstance(gc, Mapping)
        else DEFAULT_RUN_FILE_MAX_MB
    )
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        return DEFAULT_RUN_FILE_MAX_MB
    return int(value)


def declared_project_weights(
    config: Mapping[str, Any] | None,
) -> dict[str, float]:
    """The project weights one resolved configuration declares.

    Only the projects the configuration actually names are returned, with no
    default filled in, so a caller merging several configurations' declarations
    can tell a declared weight from an absent one. A weight that is not a
    positive finite number is treated as absent rather than read as zero: a
    zero-weight project would never launch, and a weight is a share of the lane
    rather than a switch.
    """
    queue = (config or {}).get(QUEUE_KEY)
    declared = (
        queue.get(QUEUE_PROJECT_WEIGHTS_KEY) if isinstance(queue, Mapping) else None
    )
    if not isinstance(declared, Mapping):
        return {}
    weights: dict[str, float] = {}
    for project, value in declared.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        weight = float(value)
        if not math.isfinite(weight) or weight <= 0:
            continue
        weights[str(project)] = weight
    return weights


def project_weights(
    config: Mapping[str, Any] | None, projects: Iterable[str] = ()
) -> dict[str, float]:
    """Each named project's fair-use weight, defaulting to equal weight.

    The weights are declared per project in flight configuration under
    ``queue.project_weights``. A project the configuration does not name -- and
    every project when the key is absent -- carries the equal default of
    ``1.0``, so a configuration that never mentions weights keeps the plain
    admission order it had. Every project named in ``projects`` is returned, so
    a caller reads one figure for every project it is about to rank.
    """
    weights = declared_project_weights(config)
    return {
        str(project): weights.get(str(project), DEFAULT_PROJECT_WEIGHT)
        for project in projects
    }


def fair_use_weights_configured(config: Mapping[str, Any] | None) -> bool:
    """Whether the configuration declares any project weight at all.

    Admission reads the lane's figure lane-wide once weights are configured,
    because the split between sessions is then reckon's own setting rather than
    the router's per-session share.
    """
    return bool(declared_project_weights(config))


def _validate_project_weights(data: Mapping[str, Any], source: str | Path) -> None:
    """Refuse weights that cannot grant a positive share of the local queue."""
    queue = data.get(QUEUE_KEY)
    if not isinstance(queue, Mapping) or QUEUE_PROJECT_WEIGHTS_KEY not in queue:
        return
    weights = queue[QUEUE_PROJECT_WEIGHTS_KEY]
    if not isinstance(weights, Mapping):
        return  # The generated schema reports the shape error.
    for project, value in weights.items():
        try:
            positive = (
                not isinstance(value, bool)
                and isinstance(value, (int, float))
                and math.isfinite(float(value))
                and value > 0
            )
        except OverflowError:
            positive = False
        if not positive:
            raise FlightConfigError(
                source,
                f"queue.project_weights.{project}",
                "must be a positive finite number",
            )


def queue_max_requests(config: Mapping[str, Any] | None) -> int:
    """How many requests one project may hold queued at once.

    Read from the resolved config's ``queue`` namespace, so a host or project
    layer retunes the depth without a code change. A config declaring no such
    key — a hand-assembled test config, or a host that never set one — falls
    back to the shipped default rather than failing, and a value that is not a
    positive integer falls back the same way rather than disabling the bound.
    """
    queue = (config or {}).get(QUEUE_KEY)
    value = (
        queue.get(QUEUE_MAX_REQUESTS_KEY, DEFAULT_QUEUE_MAX_REQUESTS)
        if isinstance(queue, Mapping)
        else DEFAULT_QUEUE_MAX_REQUESTS
    )
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        return DEFAULT_QUEUE_MAX_REQUESTS
    return int(value)


def queue_critical_priority(config: Mapping[str, Any] | None) -> int:
    """The override at which a request takes a freed slot ahead of reviews.

    A delivered run's review leads the lane, because a finished run cannot land
    without it and the sections waiting on that run cannot launch. Critical
    work takes precedence: at or above this level a request's priority override
    outranks a waiting review. Read from the resolved config's
    ``queue`` namespace so a project retunes the level, with the same fallbacks
    as :func:`queue_max_requests`: a config that sets no value, or one that is
    not a positive integer, falls back to the shipped default.
    """
    queue = (config or {}).get(QUEUE_KEY)
    value = (
        queue.get(QUEUE_CRITICAL_PRIORITY_KEY, DEFAULT_QUEUE_CRITICAL_PRIORITY)
        if isinstance(queue, Mapping)
        else DEFAULT_QUEUE_CRITICAL_PRIORITY
    )
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        return DEFAULT_QUEUE_CRITICAL_PRIORITY
    return int(value)


def queue_launch_failure_limit(config: Mapping[str, Any] | None) -> int:
    """How many failed launches in a row a request takes before it stops.

    A queued request whose launch keeps failing without reaching a model is
    re-queued so a transient cause costs one pass. A cause that never clears
    would otherwise cycle it through release, refusal and re-queue for ever,
    so past this many failures in a row the request stays ``launch-failed``,
    carrying the last failure, where its coordinator can see it. Read from the
    resolved config's ``queue`` namespace with the same fallbacks as
    :func:`queue_max_requests`.
    """
    queue = (config or {}).get(QUEUE_KEY)
    value = (
        queue.get(QUEUE_LAUNCH_FAILURE_LIMIT_KEY, DEFAULT_QUEUE_LAUNCH_FAILURE_LIMIT)
        if isinstance(queue, Mapping)
        else DEFAULT_QUEUE_LAUNCH_FAILURE_LIMIT
    )
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        return DEFAULT_QUEUE_LAUNCH_FAILURE_LIMIT
    return int(value)


def queue_repick_after_seconds(config: Mapping[str, Any] | None) -> int:
    """How long a router-chosen route may stand before launch picks again.

    A queued request waits on its upstream, and the lanes move while it waits:
    a lane reserved at dispatch can be open by the time the request launches.
    This is the age at which the stored route stops being evidence of what the
    router would answer now. Read from the resolved config's ``queue``
    namespace, with the same fallbacks as :func:`queue_max_requests`, except
    that zero is a legitimate value — it says every request is picked again at
    launch — so only a negative or non-integer value falls back.
    """
    queue = (config or {}).get(QUEUE_KEY)
    value = (
        queue.get(QUEUE_REPICK_AFTER_SECONDS_KEY, DEFAULT_QUEUE_REPICK_AFTER_SECONDS)
        if isinstance(queue, Mapping)
        else DEFAULT_QUEUE_REPICK_AFTER_SECONDS
    )
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return DEFAULT_QUEUE_REPICK_AFTER_SECONDS
    return int(value)


def queue_priority_budget(config: Mapping[str, Any] | None) -> int | None:
    """How many priority points one session may place on its unlaunched work.

    Read from the resolved config's ``queue`` namespace. A config that declares
    no such key, or a value that is not a non-negative integer, returns
    ``None``: an undeclared budget bounds nothing, which keeps every install
    that never set one behaving exactly as before. Zero is a declared budget
    and is returned as such — it says no request may carry priority at all.
    """
    queue = (config or {}).get(QUEUE_KEY)
    value = queue.get(QUEUE_PRIORITY_BUDGET_KEY) if isinstance(queue, Mapping) else None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return None
    return int(value)


def service_reload_window_seconds(config: Mapping[str, Any] | None) -> int:
    """Minimum automatic reload interval; a host flight may retune the window."""
    value = (config or {}).get("service_reload_window_seconds", 1800)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return 1800
    return value


def admission_pass_budget_seconds(config: Mapping[str, Any] | None) -> float:
    """How long one admission pass may spend launching before it ends.

    Read from the resolved config's ``admission`` namespace, so a host or
    project layer retunes the bound without a code change. A config declaring
    no such key — a hand-assembled test config, or a resolved config that never
    set one — falls back to the shipped default rather than failing, and a
    value that is not a positive finite number falls back the same way.
    """
    admission = (config or {}).get(ADMISSION_KEY)
    value = (
        admission.get(
            ADMISSION_BUDGET_SECONDS_KEY, DEFAULT_ADMISSION_PASS_BUDGET_SECONDS
        )
        if isinstance(admission, Mapping)
        else DEFAULT_ADMISSION_PASS_BUDGET_SECONDS
    )
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_ADMISSION_PASS_BUDGET_SECONDS
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        return DEFAULT_ADMISSION_PASS_BUDGET_SECONDS
    return seconds


def settle_quiet_after_seconds(config: Mapping[str, Any] | None) -> float:
    """How long a run's stream must be still before its absence means an end.

    A run that holds a live-looking phase with no worker behind it is settled
    once its launch step has left the scheduler and its stream has not grown for
    longer than this bound. The bound is far longer than the launch window a
    fresh dispatch gets, because this reading concludes that nothing will ever
    write again: a run that is only slow, or thinking without printing, must not
    be settled for it. Read from the resolved config's ``settle`` namespace, so
    a host or project layer retunes it without a code change; a config that
    declares no such key, or a value that is not a positive number, falls back
    to the shipped default rather than disabling the reading.
    """
    settle = (config or {}).get(SETTLE_KEY)
    value = (
        settle.get(SETTLE_QUIET_AFTER_HOURS_KEY, DEFAULT_SETTLE_QUIET_AFTER_HOURS)
        if isinstance(settle, Mapping)
        else DEFAULT_SETTLE_QUIET_AFTER_HOURS
    )
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return float(DEFAULT_SETTLE_QUIET_AFTER_HOURS) * 3600.0
    return float(value) * 3600.0


def _review_owned_key_shape_is_valid(shape: str, value: Any) -> bool:
    """Whether ``value`` holds the shape a reckon-owned review key declares."""
    if shape == "non_negative_integer":
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0
    if shape == "unit_interval":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and 0.0 <= value <= 1.0
        )
    return False


def _review_owned_key_shape_message(shape: str) -> str:
    """The refusal text for a review key holding the wrong shape."""
    if shape == "non_negative_integer":
        return "must be a non-negative integer"
    if shape == "unit_interval":
        return "must be a number between 0 and 1"
    return "holds an unknown shape"


def review_tier_thresholds(
    config: Mapping[str, Any] | None,
) -> tuple[int, str]:
    """Return ``(light_changed_lines, light_time_budget)`` for the light tier.

    Read from the resolved config so a host or project layer can retune the
    tiers without a code change. A config declaring no ``review.tiers`` — an
    in-process caller or a test assembled by hand — falls back to the shipped
    values rather than failing, and a declared value is kept only when it has
    the shape the schema requires, so a malformed config cannot silently widen
    the light tier.
    """
    review = (config or {}).get(REVIEW_KEY)
    tiers = review.get(REVIEW_TIERS_KEY) if isinstance(review, Mapping) else None
    if not isinstance(tiers, Mapping):
        return DEFAULT_LIGHT_CHANGED_LINES, DEFAULT_LIGHT_TIME_BUDGET
    declared_lines = tiers.get("light_changed_lines")
    lines = (
        declared_lines
        if isinstance(declared_lines, int)
        and not isinstance(declared_lines, bool)
        and declared_lines > 0
        else DEFAULT_LIGHT_CHANGED_LINES
    )
    declared_budget = tiers.get("light_time_budget")
    budget = (
        declared_budget
        if isinstance(declared_budget, str)
        and re.fullmatch(r"[0-9]+[smh]", declared_budget)
        else DEFAULT_LIGHT_TIME_BUDGET
    )
    return lines, budget


def _suite_declaration_from_mapping(
    block: Mapping[str, Any],
    key_path: str,
) -> SuiteDeclaration:
    """Parse one suite block — a ``command`` vector and a ``budget`` — by name.

    The shape ``review.suite`` and every ``review.populations`` entry share, so
    one parser reads both and a population declares exactly what the standing
    suite declares. ``key_path`` is the dotted path the refusal names, so a
    malformed block is reported at the key that holds it rather than at the
    block type.
    """
    command = block.get("command")
    if (
        not isinstance(command, (list, tuple))
        or not command
        or any(not isinstance(part, str) for part in command)
    ):
        raise FlightConfigError(
            "flight config",
            f"{key_path}.command",
            "must be a non-empty list of strings",
        )
    budget = block.get("budget")
    if not isinstance(budget, str) or re.fullmatch(r"[0-9]+[smh]", budget) is None:
        raise FlightConfigError(
            "flight config",
            f"{key_path}.budget",
            "must be an integer followed by s, m or h",
        )
    return SuiteDeclaration(command=tuple(command), budget=budget)


def review_suite(config: Mapping[str, Any] | None) -> SuiteDeclaration | None:
    """Return the suite a resolved config declares, or ``None`` when it declares none.

    The block is ``review.suite``: an argument vector run from the checkout
    root, and a budget written as an integer followed by ``s``, ``m`` or ``h``.
    Absence — no ``review`` block, no ``suite`` key, or an in-process config
    assembled by hand — is not an error: a project that declares no standing
    suite simply has none, and the caller records no run for it. A block that
    is present but malformed is refused by name rather than silently ignored,
    because a suite that looks declared and never runs is worse than one that
    was never declared.
    """
    review = (config or {}).get(REVIEW_KEY)
    suite = review.get(REVIEW_SUITE_KEY) if isinstance(review, Mapping) else None
    if suite is None:
        return None
    if not isinstance(suite, Mapping):
        raise FlightConfigError(
            "flight config",
            f"{REVIEW_KEY}.{REVIEW_SUITE_KEY}",
            "must be a mapping carrying 'command' and 'budget'",
        )
    return _suite_declaration_from_mapping(suite, f"{REVIEW_KEY}.{REVIEW_SUITE_KEY}")


def review_populations(
    config: Mapping[str, Any] | None,
) -> list[tuple[str, SuiteDeclaration]]:
    """The named populations a resolved config declares under ``review.populations``.

    Each entry is a mapping carrying ``name``, ``command`` and ``budget``: the
    two keys ``review.suite`` uses, read through the same parser, plus the name
    the row is recorded under. Absence (no ``review`` block, no ``populations``
    key, or an in-process config assembled by hand) is not an error and returns
    an empty list. A block present but malformed is refused by name rather than
    silently ignored, so a population that looks declared and never runs cannot
    read as one that was never declared.
    """
    review = (config or {}).get(REVIEW_KEY)
    populations = (
        review.get(REVIEW_POPULATIONS_KEY) if isinstance(review, Mapping) else None
    )
    if populations is None:
        return []
    if not isinstance(populations, (list, tuple)):
        raise FlightConfigError(
            "flight config",
            f"{REVIEW_KEY}.{REVIEW_POPULATIONS_KEY}",
            "must be a list of mappings carrying 'name', 'command' and 'budget'",
        )
    declared: list[tuple[str, SuiteDeclaration]] = []
    for index, entry in enumerate(populations):
        key = f"{REVIEW_KEY}.{REVIEW_POPULATIONS_KEY}[{index}]"
        if not isinstance(entry, Mapping):
            raise FlightConfigError("flight config", key, "must be a mapping")
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise FlightConfigError(
                "flight config", f"{key}.name", "must be a non-empty string"
            )
        declared.append((name, _suite_declaration_from_mapping(entry, key)))
    return declared


def placement_for(backend: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return this backend's declared placement, or None when it declares none.

    Absence is not an empty placement: a backend declaring one is launched
    inside the scheduler invocation it names, and a backend declaring none is
    launched exactly as it always has been, as a child of whoever started the
    coordinator.
    """
    if not isinstance(backend, Mapping):
        return None
    placement = backend.get("placement")
    if not isinstance(placement, Mapping) or not placement:
        return None
    return dict(placement)


def placement_requirement_entries(
    placement: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Return the requirement set a placement declares, in declaration order.

    Each entry names one thing the placement's workers need visible where they
    land: a filesystem path or a network endpoint. A placement declaring none
    requires nothing, which is the shape every configuration had before the
    field existed.
    """
    if not isinstance(placement, Mapping):
        return []
    entries = placement.get("requirements")
    if not isinstance(entries, Iterable) or isinstance(entries, (str, bytes)):
        return []
    return [dict(entry) for entry in entries if isinstance(entry, Mapping)]


def placement_scheduler_queries(
    placement: Mapping[str, Any] | None,
) -> dict[str, list[str]]:
    """The state and reason queries a placement declares for its own wrapper.

    Read from the declaration rather than from a table keyed on the wrapper's
    name, so which reporting verb answers a given scheduler is configuration.
    A key that is absent or empty is left out rather than recorded as an empty
    answer, so a caller can tell a placement that says how to ask from one that
    does not.
    """
    declared: dict[str, list[str]] = {}
    if not isinstance(placement, Mapping):
        return declared
    for key in ("state_query", "reason_query"):
        value = placement.get(key)
        if not isinstance(value, Iterable) or isinstance(value, (str, bytes)):
            continue
        tokens = [str(token) for token in value if str(token)]
        if tokens:
            declared[key] = tokens
    return declared


def _validate_arm_excluded_paths(value: Any, source: str | Path) -> None:
    """Check the paths a partitioned arm's tree may omit.

    A path is relative to the revision's root and names a directory or a file
    the project's tests never read; an absolute path or one climbing out of the
    tree would make the exclusion depend on where the arm runs, so both are
    refused rather than silently dropping nothing.
    """
    if not isinstance(value, list):
        raise FlightConfigError(
            source, "landing.arm_excluded_paths", "must be a list of relative paths"
        )
    for entry in value:
        if not isinstance(entry, str) or not entry.strip():
            raise FlightConfigError(
                source,
                "landing.arm_excluded_paths",
                "must be a list of relative paths",
            )
        path = entry.strip()
        parts = path.replace("\\", "/").split("/")
        if path.startswith("/") or ".." in parts:
            raise FlightConfigError(
                source,
                "landing.arm_excluded_paths",
                f"'{entry}' must be relative to the revision root",
            )


#: The keys a named gate profile accepts. A profile names the scheduler a
#: gate's arms run on; ``partition`` names the partition itself and ``memory``
#: is the one resource a profile must state, because a job submitting with no
#: memory, or with ``--mem=0``, requests its whole node and pends on Resources.
GATE_PROFILE_KEYS = ("partition", "reservation", "gres", "memory", "cpus", "time")

_GATE_PROFILE_TIME_RE = re.compile(r"\d+:\d{2}(?::\d{2})?|\d+\s*[smh]", re.IGNORECASE)
_GATE_PROFILE_MEMORY_RE = re.compile(r"\d+(?:\.\d+)?\s*[KMGT]?", re.IGNORECASE)


def _gate_profile_memory_is_valid(value: Any) -> bool:
    """Whether a profile's memory is a resource request the scheduler understands.

    A number is a positive megabyte count. A string is a positive amount with an
    optional ``K``/``M``/``G``/``T`` unit, as ``--mem`` accepts. Zero, a
    non-positive figure and an empty string are all refused: ``--mem=0``
    requests the whole node.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return value > 0
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not _GATE_PROFILE_MEMORY_RE.fullmatch(text):
        return False
    amount = re.match(r"\d+(?:\.\d+)?", text)
    return bool(amount) and float(amount.group()) > 0


def _gate_profile_time_is_valid(value: Any) -> bool:
    """Whether a profile's default time is a duration the scheduler will take."""
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return value > 0
    return isinstance(value, str) and bool(
        _GATE_PROFILE_TIME_RE.fullmatch(value.strip())
    )


def _validate_gate_profiles(value: Any, source: str | Path) -> None:
    """Validate a profile's shape, refusing a memory-less profile by name.

    The refusal names the profile rather than only the key path, because the
    profile a project declares is what a caller writes on ``--partition`` and a
    message that omits it leaves the caller hunting for which of several
    profiles is malformed.
    """
    if not isinstance(value, Mapping):
        raise FlightConfigError(
            source,
            "landing.gate_profiles",
            "must be a mapping of profile name to profile",
        )
    for name, profile in value.items():
        key_path = f"landing.gate_profiles.{name}"
        if not str(name).strip():
            raise FlightConfigError(source, key_path, "must name a profile")
        if not isinstance(profile, Mapping):
            raise FlightConfigError(source, key_path, "must be a mapping")
        for key in profile:
            if key not in GATE_PROFILE_KEYS:
                raise FlightConfigError(
                    source, f"{key_path}.{key}", UNKNOWN_KEY_CONSTRAINT
                )
        partition = profile.get("partition")
        if not isinstance(partition, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]+", partition
        ):
            raise FlightConfigError(
                source, f"{key_path}.partition", "must name a profile's partition"
            )
        if not _gate_profile_memory_is_valid(profile.get("memory")):
            raise FlightConfigError(
                source,
                f"{key_path}.memory",
                f"gate profile {name!r} declares no positive memory; a profile "
                "must state the memory its job requests, because an absent or "
                "zero memory requests the whole node and pends on Resources",
            )
        reservation = profile.get("reservation")
        if reservation is not None and (
            not isinstance(reservation, str) or not reservation.strip()
        ):
            raise FlightConfigError(
                source, f"{key_path}.reservation", "must name a reservation"
            )
        gres = profile.get("gres")
        if gres is not None and (not isinstance(gres, str) or not gres.strip()):
            raise FlightConfigError(source, f"{key_path}.gres", "must name a gres")
        cpus = profile.get("cpus")
        if cpus is not None and (
            isinstance(cpus, bool) or not isinstance(cpus, int) or cpus <= 0
        ):
            raise FlightConfigError(
                source, f"{key_path}.cpus", "must be a positive CPU count"
            )
        if "time" in profile and not _gate_profile_time_is_valid(profile.get("time")):
            raise FlightConfigError(
                source,
                f"{key_path}.time",
                "must be a duration: seconds, HH:MM:SS or an s/m/h suffix",
            )


def _validate_landing(data: Mapping[str, Any], source: str | Path) -> None:
    """Validate the scheduler settings owned by the landing service."""
    if "landing" not in data:
        return
    landing = data["landing"]
    if not isinstance(landing, Mapping):
        raise FlightConfigError(source, "landing", "must be a mapping")
    for key, value in landing.items():
        if key in {"measure_partition", "measure_long_partition"}:
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
                raise FlightConfigError(
                    source, f"landing.{key}", "must name a partition"
                )
        elif key == "measure_timeout_seconds":
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise FlightConfigError(
                    source, f"landing.{key}", "must be positive and finite"
                )
        elif key == "arm_excluded_paths":
            _validate_arm_excluded_paths(value, source)
        elif key == "gate_profiles":
            _validate_gate_profiles(value, source)
        else:
            raise FlightConfigError(source, f"landing.{key}", UNKNOWN_KEY_CONSTRAINT)


def validate_layer(
    data: Mapping[str, Any], source: str | Path, *, strict: bool = False
) -> list[str]:
    """Schema-check one layer, raising FlightConfigError on the first violation.

    Every layer is partial — a host config setting one backend's model is
    complete in itself — so this checks shape, types, enums, ranges, patterns and
    unknown keys, and leaves whole-config rules to :func:`_validate_resolved`.

    A key the running schema does not declare is the one violation this does
    not decide here: ``strict`` says whether it is refused. Without it the key
    is left in place and its path is returned, so a reader older than the
    config it was handed keeps working and still reports what it did not
    understand. ``reckon flight --check`` is the caller that passes it, which
    is where a typo is meant to be caught.

    The reckon-owned keys the generated schema does not carry, the plan-review
    gate's mode, the harness-home file declarations and the reserved-lane
    policies, are held out of the schema check and validated just below, so the
    generated model stays the artifact its source produces.
    """
    from pydantic import ValidationError

    from reckon._flight_schema import FlightConfig

    unknown = unknown_key_paths(data)
    if strict and unknown:
        raise FlightConfigError(source, unknown[0], UNKNOWN_KEY_CONSTRAINT)

    schema_layer = {
        key: value
        for key, value in data.items()
        if key not in RECKON_OWNED_SCHEMA_KEYS
    }
    try:
        FlightConfig.model_validate(_inject_map_keys(_schema_view(schema_layer)))
    except ValidationError as exc:
        first = exc.errors()[0]
        key_path = ".".join(str(part) for part in first.get("loc", ()))
        raise FlightConfigError(
            source, key_path, first.get("msg", "is invalid")
        ) from exc

    _validate_landing(data, source)
    _validate_project_weights(data, source)
    _validate_harness_home_files(data, source)
    _validate_plan_review_gate(data, source)
    _validate_service_queue(data, source)
    _validate_reports(data, source)
    review = data.get(REVIEW_KEY)
    if isinstance(review, Mapping):
        for key, shape in REVIEW_OWNED_KEYS.items():
            if key in review and not _review_owned_key_shape_is_valid(
                shape, review[key]
            ):
                raise FlightConfigError(
                    source, f"review.{key}", _review_owned_key_shape_message(shape)
                )

    _validate_sprint_recent_days(data, source)
    _validate_worker_mcp_servers(data, source)
    _validate_mcp_sets(data, source)
    _validate_shared_mcp_servers(data, source)
    _validate_picker_reserved_lanes(data, source)

    for backend_name, backend in (data.get("backends") or {}).items():
        if not isinstance(backend, Mapping):
            continue
        if "environment" in backend:
            environment = backend["environment"]
            key_path = f"backends.{backend_name}.environment"
            if not isinstance(environment, Mapping):
                raise FlightConfigError(source, key_path, "must be a mapping")
            for variable, value in environment.items():
                if not isinstance(variable, str) or not variable:
                    raise FlightConfigError(
                        source, key_path, "variable names must be non-empty strings"
                    )
                if not isinstance(value, str):
                    raise FlightConfigError(
                        source,
                        f"{key_path}.{variable}",
                        "must be a string",
                    )
        catalog = backend.get("catalog")
        if isinstance(catalog, Mapping):
            pattern = catalog.get("model_pattern")
            if isinstance(pattern, str) and "{model}" not in pattern:
                raise FlightConfigError(
                    source,
                    f"backends.{backend_name}.catalog.model_pattern",
                    "must contain the {model} placeholder",
                )
            if isinstance(pattern, str):
                try:
                    re.compile(pattern.replace("{model}", "model"))
                except re.error as exc:
                    raise FlightConfigError(
                        source,
                        f"backends.{backend_name}.catalog.model_pattern",
                        f"must be a valid regular expression — {exc}",
                    ) from exc

    return unknown


def _schema_model(annotation: Any) -> type | None:
    """The Pydantic model class an annotation names, or ``None``.

    Only the annotation's own branch is unwrapped: a union with ``None`` or
    with a scalar names the model beside it. A mapping or sequence field such
    as ``dict[str, BackendConfig]`` is deliberately not unwrapped here: an
    unwrap would treat the map itself as carrying ``BackendConfig``'s fields,
    which is exactly backwards — the map's keys are user data.
    """
    from pydantic import BaseModel

    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    if get_origin(annotation) in (Union, UnionType):
        for branch in get_args(annotation):
            if isinstance(branch, type) and issubclass(branch, BaseModel):
                return branch
    return None


def _union_branches(annotation: Any) -> tuple[Any, ...]:
    """The annotation as a tuple of its union members, or as itself."""
    if get_origin(annotation) in (Union, UnionType):
        return get_args(annotation)
    return (annotation,)


def _mapping_value_annotation(annotation: Any) -> Any | None:
    """The value annotation of a mapping field, or ``None``. Its keys are user data."""
    for branch in _union_branches(annotation):
        origin = get_origin(branch)
        if origin is dict or origin in (Mapping, MutableMapping):
            return get_args(branch)[1]
    return None


def _sequence_item_annotation(annotation: Any) -> Any | None:
    """The item annotation of a list or tuple field, or ``None``."""
    for branch in _union_branches(annotation):
        origin = get_origin(branch)
        if origin is list or origin is tuple:
            return get_args(branch)[0] if get_args(branch) else None
    return None


def _unknown_key_paths(value: Any, annotation: Any, prefix: str = "") -> list[str]:
    """Dotted paths of keys in ``value`` that ``annotation`` does not declare.

    The walk follows the annotation rather than a second restatement of the
    schema, so a slot added to the LinkML source reaches this check by
    regeneration alone. A mapping bound to a model names its keys as its
    fields, and a key outside them is reported; a mapping bound to ``dict``
    names its keys as user data, so only the values are walked. Sequence items
    carry their index so two entries' unknown keys are told apart, and anything
    that is neither a mapping nor a sequence ends the walk.
    """
    if isinstance(value, Mapping):
        model = _schema_model(annotation)
        if model is not None:
            fields = model.model_fields
            found: list[str] = []
            for key, item in value.items():
                path = f"{prefix}{key}"
                declared = fields.get(str(key))
                if declared is None:
                    found.append(path)
                    continue
                found.extend(_unknown_key_paths(item, declared.annotation, f"{path}."))
            return found
        inner = _mapping_value_annotation(annotation)
        if inner is None:
            return []
        return [
            path
            for key, item in value.items()
            for path in _unknown_key_paths(item, inner, f"{prefix}{key}.")
        ]
    if isinstance(value, (list, tuple)):
        inner = _sequence_item_annotation(annotation)
        if inner is None:
            return []
        return [
            path
            for index, item in enumerate(value)
            for path in _unknown_key_paths(item, inner, f"{prefix}{index}.")
        ]
    return []


def unknown_key_paths(data: Mapping[str, Any]) -> list[str]:
    """Every key path in one layer that the running schema does not declare.

    The keys reckon owns and the generated schema those layers are not checked
    against are held out first, because they are declared — just not by the
    provider-neutral schema — and reporting one as unknown would be wrong. The
    injection that supplies keyed maps their ``name`` identifier runs first
    too, so the walk sees the same mapping the model validates. Paths are
    sorted and deduplicated, so two runs over one config report identically.
    """
    from reckon._flight_schema import FlightConfig

    schema_layer = {
        key: value
        for key, value in data.items()
        if key not in RECKON_OWNED_SCHEMA_KEYS
    }
    return sorted(
        set(
            _unknown_key_paths(
                _inject_map_keys(_schema_view(schema_layer)), FlightConfig
            )
        )
    )


def _validate_resolved(config: Mapping[str, Any], sources: str) -> None:
    """Check the rules that only a fully merged config can be judged against."""
    backends = config.get("backends") or {}
    default_backend = config.get("default_backend")
    if default_backend and default_backend not in backends:
        known = ", ".join(sorted(backends)) or "none"
        raise FlightConfigError(
            sources,
            "default_backend",
            f"names backend '{default_backend}', which no layer defines "
            f"(defined backends: {known})",
        )
    local_backend = config.get("local_backend")
    if local_backend and local_backend not in backends:
        known = ", ".join(sorted(backends)) or "none"
        raise FlightConfigError(
            sources,
            "local_backend",
            f"names backend '{local_backend}', which no layer defines "
            f"(defined backends: {known})",
        )
    for backend_name, backend in backends.items():
        if not isinstance(backend, Mapping):
            continue
        catalog = backend.get("catalog")
        if not isinstance(catalog, Mapping):
            continue
        for catalog_field in ("list_command", "model_pattern"):
            if not catalog.get(catalog_field):
                raise FlightConfigError(
                    sources,
                    f"backends.{backend_name}.catalog.{catalog_field}",
                    "is required when catalog is declared",
                )
    for backend_name, backend in backends.items():
        if not isinstance(backend, Mapping):
            continue
        placement = backend.get("placement")
        if not isinstance(placement, Mapping):
            continue
        for entry in placement.get("requirements") or ():
            if not isinstance(entry, Mapping):
                continue
            named = [field for field in ("path", "endpoint") if entry.get(field)]
            if len(named) != 1:
                raise FlightConfigError(
                    sources,
                    f"backends.{backend_name}.placement.requirements"
                    f".{entry.get('name')}",
                    "must declare exactly one of path and endpoint",
                )
    for role_name, role in (config.get("roles") or {}).items():
        if not isinstance(role, Mapping):
            continue
        backend_name = role.get("backend") or default_backend
        if backend_name and backend_name not in backends:
            known = ", ".join(sorted(backends)) or "none"
            raise FlightConfigError(
                sources,
                f"roles.{role_name}.backend",
                f"names backend '{backend_name}', which no layer defines "
                f"(defined backends: {known})",
            )
        for level_map in ("by_spec_level", "by_capability_class"):
            declared = role.get(level_map) or {}
            if not isinstance(declared, Mapping):
                continue
            for level, overlay in declared.items():
                if not isinstance(overlay, Mapping):
                    continue
                overlay_backend = overlay.get("backend")
                if overlay_backend and overlay_backend not in backends:
                    known = ", ".join(sorted(backends)) or "none"
                    raise FlightConfigError(
                        sources,
                        f"roles.{role_name}.{level_map}.{level}.backend",
                        f"names backend '{overlay_backend}', which no layer defines "
                        f"(defined backends: {known})",
                    )
        backend = backends.get(backend_name) if backend_name else None
        if not isinstance(backend, Mapping):
            continue
        sandbox = role.get("sandbox") or backend.get("sandbox")
        execution_capable = role.get("execution_capable")
        if execution_capable is True and sandbox in {None, "read-only"}:
            raise FlightConfigError(
                sources,
                f"roles.{role_name}.sandbox",
                "an execution-capable role requires a sandbox that permits "
                "worktree writes",
            )
        if sandbox == "read-only" and execution_capable is not False:
            raise FlightConfigError(
                sources,
                f"roles.{role_name}.execution_capable",
                "a read-only sandbox is reserved for roles explicitly declared "
                "non-execution-capable",
            )
    capability_raise = config.get("capability_raise")
    if isinstance(capability_raise, Mapping):
        vocabulary = {
            "raised_class": capability.CAPABILITY_CLASSES,
            "raised_reasoning": capability.REASONING_LEVELS,
            "raised_verification": capability.VERIFICATION_LEVELS,
        }
        for field_name, declared in vocabulary.items():
            value = capability_raise.get(field_name)
            if value and str(value) not in declared:
                raise FlightConfigError(
                    sources,
                    f"capability_raise.{field_name}",
                    f"names {value!r}, which the capability vocabulary does not "
                    f"declare (declared: {', '.join(declared)})",
                )


# ── Merge and provenance ────────────────────────────────────────────────────


def deep_merge(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """Merge ``overlay`` onto ``base`` key by key, recursing into mappings.

    Mappings merge; everything else replaces. That distinction is the whole
    point of the layering: overriding one backend's model must leave that
    backend's other keys standing, while a list-valued key like ``summary.at``
    is a single choice and replaces wholesale.
    """
    merged = dict(base)
    for key, value in overlay.items():
        current = merged.get(key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            merged[key] = deep_merge(current, value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _record_provenance(
    data: Mapping[str, Any],
    layer: str,
    provenance: dict[str, str],
) -> None:
    """Stamp ``layer`` onto every leaf key path present in ``data``.

    The walk is ``_leaf_paths``, the module's one definition of a leaf, so a
    change to what counts as a leaf moves provenance with the lane expansion
    rather than leaving the two to be kept in step by hand.
    """
    for path in _leaf_paths(data):
        provenance[path] = layer


def _leaf_paths(data: Mapping[str, Any], prefix: str = "") -> Iterator[str]:
    """Yield the dotted path of every leaf key in ``data``.

    This is the module's one leaf rule: a non-empty mapping recurses and
    everything else — a scalar, an empty mapping, a list — is a leaf.
    ``_record_provenance`` walks through it, so provenance and the lane
    expansion cannot disagree on which paths are leaves.
    """
    for key, value in data.items():
        path = f"{prefix}{key}"
        if isinstance(value, Mapping) and value:
            yield from _leaf_paths(value, prefix=f"{path}.")
        else:
            yield path


def _sorted(value: Any) -> Any:
    """Return ``value`` with every mapping key ordered, recursively.

    Deterministic ordering is a contract of the machine output: an agent
    diffing two runs must see a change only where a value changed.
    """
    if isinstance(value, Mapping):
        return {key: _sorted(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_sorted(item) for item in value]
    return value


def unresolved_environment_references(
    backend: Mapping[str, Any],
) -> list[tuple[str, str]]:
    """Return configured variable names paired with missing references."""
    unresolved: list[tuple[str, str]] = []
    environment = backend.get("environment")
    if not isinstance(environment, Mapping):
        return unresolved
    for variable, raw_value in environment.items():
        for match in _ENVIRONMENT_REFERENCE.finditer(str(raw_value)):
            referenced = match.group(1)
            if referenced not in os.environ:
                unresolved.append((str(variable), referenced))
    return unresolved


def expand_backend_environment(
    backend_name: str,
    backend: Mapping[str, Any],
    *,
    source: str = "<resolved flight>",
) -> dict[str, str]:
    """Expand one selected backend's environment or raise a typed error."""
    environment = backend.get("environment")
    if not isinstance(environment, Mapping):
        return {}
    expanded: dict[str, str] = {}
    for variable, raw_value in environment.items():
        key_path = f"backends.{backend_name}.environment.{variable}"

        def replace_reference(
            match: re.Match[str], *, resolved_key_path: str = key_path
        ) -> str:
            referenced = match.group(1)
            if referenced not in os.environ:
                raise FlightConfigError(
                    source,
                    resolved_key_path,
                    f"references unset environment variable {referenced!r}",
                )
            return os.environ[referenced]

        expanded[str(variable)] = _ENVIRONMENT_REFERENCE.sub(
            replace_reference, str(raw_value)
        )
    return expanded


def _apply_catalogue(
    merged: dict[str, Any],
    catalogue: Mapping[str, Any],
    provenance: dict[str, str],
) -> None:
    """Fill catalogue keys for backends another layer already defines.

    The two rules the catalogue layer exists to hold live here. A catalogue
    entry for a backend no other layer declares is skipped, so the catalogue
    alone never creates a backend and another workstation sees no phantom
    candidate. A key a higher layer already supplied is left standing, so the
    catalogue is a default rather than an override; the value it did not need
    to supply stays attributed to the layer that supplied it.
    """
    catalogue_backends = catalogue.get("backends")
    merged_backends = merged.get("backends")
    if not isinstance(catalogue_backends, Mapping):
        return
    if not isinstance(merged_backends, Mapping):
        return
    for backend_name, entry in catalogue_backends.items():
        if not isinstance(entry, Mapping):
            continue
        target = merged_backends.get(backend_name)
        if not isinstance(target, dict):
            continue
        for key, value in entry.items():
            if key in target:
                continue
            target[key] = copy.deepcopy(value)
            provenance[f"backends.{backend_name}.{key}"] = CATALOGUE_LAYER


def _catalogue_shadows(
    catalogue: Mapping[str, Any],
    layer_data: Mapping[str, tuple[str | None, Mapping[str, Any]]],
) -> list[dict[str, str]]:
    """Report every higher-layer value that overrides a catalogue value.

    A host, project or override value for a key the catalogue also carries
    wins the merge silently, so the merge alone cannot show that the catalogue
    is ready to supply it. Walking the raw layers here makes the shadow
    visible, naming the key, the backend and the file that supplied the
    winning value — which is what lets a later commit empty those keys from
    the host layer knowing the resolved values will not move.
    """
    catalogue_backends = catalogue.get("backends")
    if not isinstance(catalogue_backends, Mapping):
        return []
    shadows: list[dict[str, str]] = []
    for layer_name, (path, data) in layer_data.items():
        if layer_name == CATALOGUE_LAYER:
            continue
        backends = data.get("backends")
        if not isinstance(backends, Mapping):
            continue
        for backend_name, entry in backends.items():
            if not isinstance(entry, Mapping):
                continue
            catalogue_entry = catalogue_backends.get(backend_name)
            if not isinstance(catalogue_entry, Mapping):
                continue
            for key in catalogue_entry:
                if key not in entry:
                    continue
                shadows.append(
                    {
                        "backend": str(backend_name),
                        "key": str(key),
                        "layer": layer_name,
                        "file": str(path) if path is not None else "",
                    }
                )
    return sorted(shadows, key=lambda item: (item["backend"], item["key"]))


def _lane_model_keys() -> tuple[str, ...]:
    """The model-level keys a lane model contributes to its expanded entry.

    Derived from the generated ``LaneModelConfig`` rather than restated here,
    so a slot added to the schema reaches expansion without a second edit and
    the two cannot drift. Everything in a lane block that is not one of these
    is lane-level and applies to every entry the lane expands to.
    """
    from reckon._flight_schema import LaneModelConfig

    return tuple(name for name in LaneModelConfig.model_fields if name != "name")


LANE_MODEL_KEYS = _lane_model_keys()


def lane_model_entry(
    lane_level: Mapping[str, Any],
    model: Mapping[str, Any] | None,
    lane_name: str,
    model_key: str | None,
    *,
    derived_from: str | None = None,
) -> dict[str, Any]:
    """Build one backend entry from a lane and one of its models.

    The lane block supplies the keys every entry shares (placement, launch,
    command, the documents, the windows); the model supplies the keys that
    differ between the lane's models (identifier, effort, alias, rates, and a
    time budget that overrides the lane's). ``lane`` and ``model_key`` are
    written on every entry so a reader of ``backends`` never re-derives the
    pair, and ``derived_from`` marks an entry that exists only because a legacy
    backend name still resolves through it.
    """
    entry = copy.deepcopy(dict(lane_level))
    if isinstance(model, Mapping):
        for key in LANE_MODEL_KEYS:
            value = model.get(key)
            if value is not None:
                entry[key] = copy.deepcopy(value)
    entry["lane"] = lane_name
    if model_key is not None:
        entry["model_key"] = model_key
    if derived_from is not None:
        entry["derived_from"] = derived_from
    return entry


def select_lane_model(
    config: Mapping[str, Any], backend_name: str, lane_name: str, model_key: str
) -> Mapping[str, Any]:
    """Select a declared non-default model on its lane backend for dispatch.

    Legacy pair backends already contain their model's settings. The lane's
    default entry also stays exactly as resolved, including any backend-level
    values inherited from older configuration layers.
    """
    lane = (config.get("lanes") or {}).get(lane_name) or {}
    if backend_name != lane_name or model_key == lane.get("default_model"):
        return config
    lane_level = {
        key: value
        for key, value in lane.items()
        if key not in ("models", "default_model", "name")
    }
    selected = lane_model_entry(
        lane_level, lane["models"][model_key], lane_name, model_key
    )
    return {**config, "backends": {**config["backends"], backend_name: selected}}


def _lane_provenance(
    lane_name: str,
    backend_name: str,
    lane_level: Mapping[str, Any],
    model: Mapping[str, Any] | None,
    model_key: str | None,
    derived_from: str | None,
    provenance: dict[str, str],
    provenance_sources: dict[str, str],
) -> None:
    """Record where each key expansion wrote onto an entry came from.

    A copied key names the layer of the ``lanes.*`` key whose value it carries,
    which is the layer of the winning value rather than of an earlier layer that
    filled the same path, and the source mapping names that ``lanes.*`` key. The
    synthesised keys name the expansion itself: no layer declared them, so no
    source key exists to point at.
    """

    def copied(leaf: str, source: str) -> None:
        path = f"backends.{backend_name}.{leaf}"
        layer = provenance.get(source)
        if layer is not None:
            provenance[path] = layer
        provenance_sources[path] = source

    for leaf in _leaf_paths(lane_level):
        copied(leaf, f"lanes.{lane_name}.{leaf}")
    if isinstance(model, Mapping):
        for key in LANE_MODEL_KEYS:
            value = model.get(key)
            if value is None:
                continue
            for leaf in _leaf_paths({key: value}):
                copied(leaf, f"lanes.{lane_name}.models.{model_key}.{leaf}")

    synthesised = ["lane"]
    if model_key is not None:
        synthesised.append("model_key")
    if derived_from is not None:
        synthesised.append("derived_from")
    for leaf in synthesised:
        provenance[f"backends.{backend_name}.{leaf}"] = EXPANSION_LAYER


def expand_lanes(
    merged: dict[str, Any],
    provenance: dict[str, str],
    provenance_sources: dict[str, str],
) -> None:
    """Expand each declared ``lanes:`` block into ``backends:`` entries in place.

    A lane becomes an entry named after the lane (carrying its default model),
    and — for every model whose derived name ``<lane>-<key>`` is already a
    declared backend name — a further entry under that name. The derivation is
    the compatibility lever: while a legacy name is still declared it resolves
    exactly as before, and the ``derived_from`` marker lets ``reckon flight``
    count how many remain. A layer that declares no lanes leaves ``backends``
    exactly as it found it, so nothing moves until a declaration does.

    Every key of every entry built here is recorded in ``provenance`` (a bare
    layer name) and ``provenance_sources`` (the ``lanes.*`` key it came from),
    so a reader of either surface can see which lane key set each value instead
    of finding the entry attributed to the layer that happened to fill the
    backend first.
    """
    lanes = merged.get("lanes")
    if not isinstance(lanes, Mapping) or not lanes:
        return
    backends = merged.get("backends")
    if not isinstance(backends, dict):
        backends = {}
        merged["backends"] = backends
    legacy_names = set(backends)
    for lane_name, lane in lanes.items():
        if not isinstance(lane, Mapping):
            continue
        lane_level = {
            key: value
            for key, value in lane.items()
            if key not in ("models", "default_model", "name")
        }
        models = lane.get("models")
        models = models if isinstance(models, Mapping) else {}
        default_key = lane.get("default_model")
        default_model = models.get(default_key) if default_key else None
        entries: list[tuple[str, Mapping[str, Any] | None, str | None, str | None]] = [
            (lane_name, default_model, default_key or None, None)
        ]
        for key, model in models.items():
            derived_name = f"{lane_name}-{key}"
            if derived_name not in legacy_names:
                continue
            entries.append(
                (
                    derived_name,
                    model if isinstance(model, Mapping) else None,
                    key,
                    f"lanes.{lane_name}.models.{key}",
                )
            )
        for name, model, model_key, derived_from in entries:
            entry = lane_model_entry(
                lane_level, model, lane_name, model_key, derived_from=derived_from
            )
            existing = backends.get(name)
            if isinstance(existing, Mapping):
                entry = deep_merge(copy.deepcopy(dict(existing)), entry)
            backends[name] = entry
            _lane_provenance(
                lane_name,
                name,
                lane_level,
                model,
                model_key,
                derived_from,
                provenance,
                provenance_sources,
            )


def resolve(
    project: str | None = None,
    *,
    overrides: Mapping[str, Any] | None = None,
    host_path: str | Path | None = None,
    project_path: str | Path | None = None,
    checkout_path: str | Path | None = None,
    shipped_path: str | Path | None = None,
    catalogue_path: str | Path | None = None,
    strict: bool = False,
) -> ResolvedFlight:
    """Resolve the layers into one config plus per-key provenance.

    ``project`` selects the project layer; without it only shipped, host and
    override contribute. ``overrides`` is the prompt layer — the runtime choice
    for the current task, which always wins. The model catalogue rides between
    the shipped defaults and the host layer: its values fill keys a higher
    layer leaves unset, and it never creates a backend no higher layer defines.

    ``strict`` decides what a key the running schema does not declare does: a
    resolution for a reader ignores it and reports its path on
    :attr:`ResolvedFlight.unknown_keys`, and one made by ``reckon flight
    --check`` refuses it. The difference is the caller, not the layer — the
    same resolution is made either way.
    """
    shipped_file = Path(shipped_path) if shipped_path else shipped_defaults_path()
    host_file = Path(host_path) if host_path else host_config_path()
    catalogue_file = Path(catalogue_path) if catalogue_path else model_catalogue_path()

    project_file: Path | None = None
    if project_path is not None:
        project_file = Path(project_path)
    elif project:
        project_file = project_config_path(project, checkout_path)

    candidates: list[tuple[str, Path | None, Mapping[str, Any] | None]] = [
        ("shipped", shipped_file, None),
        ("host", host_file, None),
        ("project", project_file, None),
        ("override", None, overrides),
    ]

    merged: dict[str, Any] = {}
    provenance: dict[str, str] = {}
    provenance_sources: dict[str, str] = {}
    layers: list[LayerSource] = []
    contributing: list[str] = []
    warnings: list[str] = []
    unknown_keys: list[str] = []
    # The raw data of each non-catalogue layer, kept so the shadow report can
    # name which higher layer supplied a value the catalogue also carries.
    layer_data: dict[str, tuple[str | None, Mapping[str, Any]]] = {}

    for name, path, inline in candidates:
        if inline is not None:
            data = dict(inline)
            source: str | Path = "<override>"
        elif path is None:
            layers.append(LayerSource(name=name, path=None, present=False))
            continue
        else:
            data = read_layer_file(path)
            source = path
        present = bool(data)
        layers.append(
            LayerSource(
                name=name,
                path=None if path is None else str(path),
                present=present,
            )
        )
        if not present:
            continue
        data, compatibility_warnings = _ignore_removed_backend_keys(data, source)
        warnings.extend(compatibility_warnings)
        unknown_keys.extend(validate_layer(data, source, strict=strict))
        merged = deep_merge(merged, data)
        _record_provenance(data, name, provenance)
        layer_data[name] = (
            None if path is None else str(path),
            data,
        )
        contributing.append(str(source))

    if not merged:
        raise FlightConfigError(
            shipped_file, "", "shipped defaults are missing or empty"
        )

    # The catalogue is applied after the other layers rather than inside the
    # loop: it fills a key only for a backend some layer already defines, so it
    # must see the merged result to know which backends exist.
    catalogue = read_layer_file(catalogue_file)
    if catalogue:
        unknown_keys.extend(validate_layer(catalogue, catalogue_file, strict=strict))
        _apply_catalogue(merged, catalogue, provenance)
        contributing.append(str(catalogue_file))
    # Lanes are expanded after every layer — catalogue included — has merged,
    # so an override written on a lane key reaches the expansion rather than
    # being dropped by it. A layer declaring no lanes leaves `backends` alone.
    expand_lanes(merged, provenance, provenance_sources)
    shadows = _catalogue_shadows(catalogue, layer_data)

    _validate_resolved(merged, " + ".join(contributing))
    return ResolvedFlight(
        config=ResolvedConfig(_sorted(merged), warnings=warnings),
        provenance=dict(sorted(provenance.items())),
        provenance_sources=dict(sorted(provenance_sources.items())),
        layers=layers,
        warnings=warnings,
        shadows=shadows,
        unknown_keys=sorted(set(unknown_keys)),
    )


def select_local_backend(config: Mapping[str, Any]) -> ResolvedConfig:
    """Return one dispatch overlay selecting the declared local backend."""
    local_backend = str(config.get("local_backend") or "").strip()
    if not local_backend:
        raise FlightConfigError(
            "<resolved flight>",
            "local_backend",
            "must be set before `reckon crew dispatch --local` can route work",
        )
    backends = config.get("backends") or {}
    if local_backend not in backends:
        known = ", ".join(sorted(backends)) or "none"
        raise FlightConfigError(
            "<resolved flight>",
            "local_backend",
            f"names backend '{local_backend}', which no layer defines "
            f"(defined backends: {known})",
        )
    return ResolvedConfig(
        deep_merge(config, {"default_backend": local_backend}),
        warnings=getattr(config, "warnings", ()),
    )


# ── Input modalities ────────────────────────────────────────────────────────

#: Input modalities a named profile requires of the lane that serves it.
#:
#: The profile names what the work needs from its lane, so eligibility comes
#: from the work rather than from whoever picks a backend and hopes. The text
#: profile requires nothing: every lane receives a prompt, so demanding a
#: declaration for it would refuse every backend whose layer predates the slot.
#: A profile that needs a modality beyond the prompt lists it here, and a lane
#: that does not declare it cannot serve that profile.
PROFILE_INPUT_MODALITIES: dict[str, tuple[str, ...]] = {
    "text": (),
    "figure": ("image",),
}


def input_modalities_required(profile: str) -> tuple[str, ...]:
    """Return the input modalities a named profile requires of its lane."""
    try:
        return PROFILE_INPUT_MODALITIES[profile]
    except KeyError:
        known = ", ".join(sorted(PROFILE_INPUT_MODALITIES)) or "none"
        raise FlightConfigError(
            "<profile>",
            "profile",
            f"names profile '{profile}', which declares no input modalities "
            f"(known profiles: {known})",
        ) from None


def normalise_input_modalities(declared: Any) -> tuple[str, ...]:
    """Normalise one lane's declared input modalities into comparable words.

    One read of the declaration is what keeps its two consumers agreeing: the
    review-lane selection that admits a lane to a figure review and the
    dispatch that names that lane its figure both ask this function, so a lane
    cannot be admitted on a spelling the naming path does not recognise. A
    declaration written as one string is read as a comma-separated list, and
    each entry is stripped and case-folded, so ``[IMAGE]`` and ``[' image ']``
    name an image exactly as ``image`` does. Absence is read as no declared
    modality rather than as every modality: a lane that does not say it
    receives an image is treated as not receiving one, which is what turns a
    silent wrong verdict into a refusal.
    """
    if declared is None:
        return ()
    entries = declared.split(",") if isinstance(declared, str) else declared
    return tuple(str(modality).strip().casefold() for modality in entries)


def declared_input_modalities(
    config: Mapping[str, Any], backend: str
) -> tuple[str, ...]:
    """Return the input modalities a backend declares, empty when none are."""
    backends = config.get("backends") or {}
    entry = backends.get(backend) or {}
    return normalise_input_modalities(entry.get("input_modalities"))


def missing_input_modalities(
    config: Mapping[str, Any], backend: str, profile: str
) -> tuple[str, ...]:
    """Return the modalities ``profile`` requires that ``backend`` lacks."""
    declared = declared_input_modalities(config, backend)
    return tuple(
        modality
        for modality in input_modalities_required(profile)
        if modality not in declared
    )


# ── Availability ────────────────────────────────────────────────────────────


def probe_availability(
    config: Mapping[str, Any],
    *,
    probe_auth: bool = False,
) -> dict[str, dict[str, Any]]:
    """Report whether each `cli` backend is on PATH and appears authenticated.

    Reported, never acted on: a backend that is configured but missing stays in
    the resolved config, and the caller decides whether to degrade to another
    one. Silently rerouting would hide exactly the misconfiguration this is for.

    Authentication is only knowable per provider, and reckon knows no providers,
    so it runs the backend's own ``auth_check`` argument vector — user data —
    and reports its exit status. That spawns a process, so it happens only when
    asked for; otherwise authentication is reported as unprobed.

    ``command_found`` reports that the launcher exists on the process PATH or on
    the search path the backend declares in the flight layer. A directory
    declared only in a project's own layer is searched too, because the entry
    read here is the resolved one, so the report and a launch agree about a
    backend the launcher's environment would miss. ``command_source`` names
    which search held it: ``"PATH"`` or the declared directory. A backend
    can also declare ``endpoints_document`` — a document publishing the endpoints
    its lane currently serves — and ``serving`` is read from that document, so a
    lane whose wrapper exists but lists no live endpoint is distinguishable from
    one that can actually serve. A backend may further declare ``lane_document``
    — the document its lane publishes with the reading of its own state,
    headroom and binding observation — and that reading is reported beside the
    serving verdict.
    """
    report: dict[str, dict[str, Any]] = {}
    for name, backend in sorted((config.get("backends") or {}).items()):
        if not isinstance(backend, Mapping):
            continue
        launch = backend.get("launch")
        if launch != "cli":
            report[name] = {
                "launch": launch,
                "command": None,
                "command_found": True,
                "command_path": None,
                "command_source": None,
                "authenticated": None,
                "detail": "in-harness backend needs no external command",
                **_probe_serving(backend),
                **_probe_lane_document(backend),
            }
            continue
        command = backend.get("command")
        located = shutil.which(command) if command else None
        source: str | None = "PATH" if located is not None else None
        declared: list[str] = []
        if command:
            from reckon.crew.dispatch_launch import declared_backend_search_path

            declared = declared_backend_search_path(backend)
            if located is None:
                located, source = _locate_declared_command(command, declared)
        entry: dict[str, Any] = {
            "launch": launch,
            "command": command,
            "command_found": located is not None,
            "command_path": located,
            "command_source": source,
            "authenticated": None,
            "detail": "",
        }
        entry.update(_probe_serving(backend))
        entry.update(_probe_lane_document(backend))
        unresolved = unresolved_environment_references(backend)
        if unresolved:
            variable, referenced = unresolved[0]
            entry["detail"] = (
                f"environment variable {variable!r} references unset "
                f"dispatcher variable {referenced!r}"
            )
        elif not command:
            entry["detail"] = "backend declares launch: cli but no command"
        elif located is None:
            entry["detail"] = (
                f"'{command}' is not on PATH or the declared search path "
                f"({os.pathsep.join(declared)})"
                if declared
                else f"'{command}' is not on PATH"
            )
        else:
            entry.update(_probe_auth(backend, probe_auth=probe_auth))
            entry.update(_probe_catalog(backend))
        report[name] = entry
    return report


def _locate_declared_command(
    command: str, declared: Iterable[str]
) -> tuple[str | None, str | None]:
    """Locate a command in the declared directories, naming the one that held it.

    The process PATH is searched before this, so only a command it misses
    reaches here; the returned source is ``"PATH"`` never, and the declared
    directory makes the finding distinguishable from one the launcher resolved.
    """
    for directory in declared:
        candidate = os.path.join(directory, command)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate, directory
    return None, None


def configured_model_aliases(backend: Mapping[str, Any]) -> tuple[str, ...]:
    """The names a backend's model may appear under in a published document.

    A launcher's dialect resolves the configured ``model`` to the identifier
    the endpoint reports (``local/deepseek-v4.1-flash`` is served as
    ``deepseek-v4.1-flash``), so a document may list either spelling. Both are
    returned, the dialect's name first because it is what the endpoint itself
    answers with. A dialect that cannot be resolved leaves the configured
    ``model`` alone rather than failing the read: an unrecognised launcher
    degrades the join, it does not stop the deployment being described.
    """
    from reckon import _backends

    names: list[str] = []
    try:
        alias = _backends.dialect_for(backend).serving_model(backend)
    except (_backends.BackendError, KeyError, TypeError):
        alias = None
    for name in (alias, backend.get("model")):
        text = str(name or "").strip()
        if text and text not in names:
            names.append(text)
    return tuple(names)


def endpoints_document_reading(backend: Mapping[str, Any]) -> dict[str, Any]:
    """Read a backend's published endpoints document, once for every reader.

    The document is a local JSON file listing the live endpoints; it is read
    directly and never over the network. ``state`` says what was established:

    ``absent``      the backend declares no document
    ``unreadable``  the declared file cannot be read
    ``malformed``   it is not JSON, or carries no ``endpoints`` list
    ``empty``       it lists no endpoints
    ``read``        ``endpoints`` holds the listed entries

    Every state other than ``read`` and ``empty`` is unknown rather than zero:
    a deployment that publishes nothing is not evidence that it cannot serve.
    ``aliases`` carries the model names this backend's model may be listed
    under, so each caller joins on the same set instead of re-deriving it.
    """
    aliases = configured_model_aliases(backend)
    reading: dict[str, Any] = {
        "path": None,
        "state": "absent",
        "detail": "backend declares no endpoints document",
        "endpoints": [],
        "aliases": aliases,
        "served_model_ids": [],
    }
    document = backend.get("endpoints_document")
    if not document:
        return reading
    path = Path(str(document)).expanduser()
    reading["path"] = str(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        reading["state"] = "unreadable"
        reading["detail"] = f"endpoints document {str(path)!r} cannot be read — {exc}"
        return reading
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        reading["state"] = "malformed"
        reading["detail"] = f"endpoints document {str(path)!r} is not valid JSON — {exc}"
        return reading
    endpoints = payload.get("endpoints") if isinstance(payload, Mapping) else None
    if not isinstance(endpoints, list):
        reading["state"] = "malformed"
        reading["detail"] = f"endpoints document {str(path)!r} has no 'endpoints' list"
        return reading
    reading["endpoints"] = endpoints
    reading["served_model_ids"] = [
        str(endpoint.get("model_id"))
        for endpoint in endpoints
        if isinstance(endpoint, Mapping)
        and endpoint.get("model_id") is not None
        and str(endpoint.get("model_id")) in aliases
    ]
    reading["state"] = "read" if endpoints else "empty"
    reading["detail"] = (
        f"endpoints document {str(path)!r} lists {len(endpoints)} endpoint(s)"
    )
    return reading


def served_context_tokens(
    backend: Mapping[str, Any], *, name: str = ""
) -> dict[str, Any]:
    """The narrowest context a backend's own endpoints are published to serve.

    Only entries whose ``model_id`` is one of this backend's aliases are read: a
    document may list several models, and the narrowest matching entry is the
    one a request for this backend's model would land on. A pooled census across
    models would answer with a neighbour's figure — a different lane's
    deployment — so a backend naming no model at all reads unknown.
    """
    reading = endpoints_document_reading(backend)
    subject = f"backend {name!r}" if name else "the configured model"
    if reading["state"] == "empty":
        return {
            "state": "unknown",
            "tokens": None,
            "detail": f"endpoints document {reading['path']!r} lists no endpoints",
        }
    if reading["state"] != "read":
        return {"state": "unknown", "tokens": None, "detail": reading["detail"]}
    endpoints = reading["endpoints"]
    aliases = reading["aliases"]
    offered = [
        str(endpoint.get("model_id"))
        if isinstance(endpoint, Mapping) and endpoint.get("model_id") is not None
        else "<no model id>"
        for endpoint in endpoints
    ]
    if not aliases:
        return {
            "state": "unknown",
            "tokens": None,
            "detail": (
                f"{subject} names no model to join against endpoints document "
                f"{reading['path']!r}; offered: {', '.join(offered) or '<none>'}"
            ),
        }
    served: list[int] = []
    for endpoint in endpoints:
        if not isinstance(endpoint, Mapping):
            continue
        model_id = endpoint.get("model_id")
        if model_id is None or str(model_id) not in reading["served_model_ids"]:
            continue
        context = endpoint.get("max_context")
        if isinstance(context, bool) or not isinstance(context, int):
            continue
        if context > 0:
            served.append(context)
    if not served:
        return {
            "state": "unknown",
            "tokens": None,
            "detail": (
                f"endpoints document {reading['path']!r} publishes no max_context "
                f"for {subject}; offered: {', '.join(offered) or '<none>'}"
            ),
        }
    narrowest = min(served)
    return {
        "state": "served",
        "tokens": narrowest,
        "detail": (
            f"endpoints document {reading['path']!r} serves a max_context of "
            f"{narrowest} tokens for {subject} "
            f"(configured model {', '.join(aliases) or '<unqualified>'})"
        ),
    }


def _probe_serving(backend: Mapping[str, Any]) -> dict[str, Any]:
    """Report whether a backend's lane can serve, read from its declared document.

    A backend declaring no ``endpoints_document`` reports ``unknown``: absence of
    a declaration is not evidence the lane is down. An empty document reports
    ``not-serving``. A document listing an endpoint for this backend's model
    reports ``serving``; the same document whose listed models match none of
    them reports ``mismatch``, so a lane that is up but serving the wrong
    checkpoint is told apart from one that is down. A document that is missing,
    unreadable or unparsable reports ``unknown`` rather than a guess.

    The document read and the model join are ``endpoints_document_reading``'s,
    shared with the context-fit guard so the two never disagree about what a
    published document says.
    """
    reading = endpoints_document_reading(backend)
    state = reading["state"]
    if state in {"absent", "unreadable", "malformed"}:
        return {"serving": "unknown", "serving_detail": reading["detail"]}
    path = reading["path"]
    endpoints = reading["endpoints"]
    if state == "empty":
        return {
            "serving": "not-serving",
            "serving_detail": f"endpoints document {path!r} lists no endpoints",
        }
    aliases = reading["aliases"]
    configured_model = aliases[0] if aliases else None
    if reading["served_model_ids"]:
        return {
            "serving": "serving",
            "serving_detail": (
                f"endpoints document {path!r} lists {len(endpoints)} endpoint(s), "
                f"serving configured model {configured_model!r}"
            ),
        }
    served = ", ".join(
        str(endpoint.get("model_id"))
        for endpoint in endpoints
        if isinstance(endpoint, Mapping) and endpoint.get("model_id") is not None
    )
    return {
        "serving": "mismatch",
        "serving_detail": (
            f"endpoints document {path!r} lists {len(endpoints)} endpoint(s), "
            f"none serving configured model {configured_model!r}; "
            f"offered: {served or '<endpoints carry no model id>'}"
        ),
    }


def _observation_age(stamp: object) -> float | None:
    """Return seconds since an observation stamp, or None if it cannot be aged.

    Both an epoch-seconds number and an ISO-8601 string are accepted; a string
    without an explicit zone is read as UTC. Anything else — a missing stamp, an
    unparsable one, one padded with whitespace, one suffixed with a lowercase
    zone marker — returns None, so an undated reading is never silently treated
    as current.
    """
    if isinstance(stamp, bool):
        return None
    if isinstance(stamp, (int, float)):
        return max(0.0, time.time() - float(stamp))
    if not isinstance(stamp, str):
        return None
    if stamp != stamp.strip() or stamp.endswith("z"):
        return None
    parsed = parse_utc(stamp)
    if parsed is None:
        return None
    return max(0.0, (datetime.now(UTC) - parsed).total_seconds())


def _lane_document_headroom(payload: Mapping[str, Any]) -> int | float | str:
    """Return the admission-limited headroom the shared reader resolves.

    A lane's own engine headroom does not account for the router's admission
    FIFO, so a document carrying ``router_generation_gate`` (or a published
    ``admission`` block) reports the slots actually available at the router.
    Resolving it through the shared reader keeps this probe's figure identical
    to ``crew(view="lanes")`` and the dispatch carry, which read the same
    document. A figure that does not resolve stays ``unknown``, never zero.
    """
    # Imported here rather than at module scope: the ``reckon.crew`` facade
    # imports this module while building its own package path, so a top-level
    # import would resolve ``reckon.crew`` before it is a package.
    from reckon.crew import lane_document

    value = lane_document.read_lane_document(payload).get("headroom")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "unknown"
    return value


def _probe_lane_document(backend: Mapping[str, Any]) -> dict[str, Any]:
    """Report a backend's lane reading, taken from its declared lane document.

    A backend declaring no ``lane_document`` reports ``unknown``: absence of a
    declaration is not evidence the lane is down. The document is a local JSON
    file a serving lane publishes, carrying the lane's measured ``state``, its
    remaining ``headroom``, whether a worker binding was ``binding_observed``,
    the ``observed_at`` stamp the reading was taken at, and the
    ``suggested_shelf_life_seconds`` the lane itself suggests the reading stays
    fresh for. It is read directly and never over the network.

    A reading older than its own suggested shelf life reports ``lane_state:
    "unknown"`` while keeping the measured figure and its age, so a reader can
    see both what was measured and how stale it is. A document that is missing,
    unreadable, unparsable, not an object, or carries no recognizable state or
    stamp reports ``unknown`` with a reason and never raises: absence of a
    signal is not evidence of a healthy lane. A measured zero headroom stays a
    number and stays distinct from the ``"unknown"`` an unavailable lane reports.
    """
    base: dict[str, Any] = {
        "lane_state": "unknown",
        "lane_headroom": "unknown",
        "lane_binding_observed": None,
        "lane_age_seconds": None,
        "lane_shelf_life_seconds": None,
        "lane_detail": "",
    }
    document = backend.get("lane_document")
    if not document:
        return {**base, "lane_detail": "backend declares no lane document"}
    path = Path(str(document)).expanduser()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            **base,
            "lane_detail": f"lane document {str(path)!r} cannot be read — {exc}",
        }
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        return {
            **base,
            "lane_detail": f"lane document {str(path)!r} is not valid JSON — {exc}",
        }
    if not isinstance(payload, Mapping):
        return {
            **base,
            "lane_detail": f"lane document {str(path)!r} does not hold a JSON object",
        }

    state_raw = payload.get("state")
    state_verdict = str(state_raw).strip() if state_raw is not None else ""
    headroom = _lane_document_headroom(payload)
    binding = payload.get("binding_observed")
    if not isinstance(binding, bool):
        binding = None
    shelf_life = payload.get("suggested_shelf_life_seconds")
    shelf_life = (
        float(shelf_life)
        if isinstance(shelf_life, (int, float)) and not isinstance(shelf_life, bool)
        else None
    )
    age = _observation_age(payload.get("observed_at"))

    report = {
        "lane_state": state_verdict or "unknown",
        "lane_headroom": headroom,
        "lane_binding_observed": binding,
        "lane_age_seconds": age,
        "lane_shelf_life_seconds": shelf_life,
        "lane_detail": "",
    }
    if not state_verdict:
        report["lane_state"] = "unknown"
        report["lane_detail"] = (
            f"lane document {str(path)!r} carries no recognizable state"
        )
    elif age is None:
        report["lane_state"] = "unknown"
        report["lane_detail"] = (
            f"lane document {str(path)!r} carries no observation stamp; "
            "an undated reading cannot describe the present"
        )
    elif shelf_life is not None and age > shelf_life:
        report["lane_state"] = "unknown"
        report["lane_detail"] = (
            f"lane document {str(path)!r} reading is {age:.0f}s old, older than "
            f"its own {shelf_life:.0f}s suggested shelf life"
        )
    else:
        report["lane_detail"] = (
            f"lane document {str(path)!r} reports state {state_verdict!r}"
        )
    return report


def _probe_catalog(backend: Mapping[str, Any]) -> dict[str, Any]:
    """Report whether the configured model appears in a declared catalog."""
    catalog = backend.get("catalog")
    if not isinstance(catalog, Mapping):
        return {}
    model = str(backend.get("model") or "")
    command = catalog.get("list_command")
    pattern = catalog.get("model_pattern")
    if not model:
        return {
            "model_served": False,
            "detail": "catalog declared but backend has no configured model",
        }
    if not command or not pattern:
        return {
            "model_served": False,
            "detail": "catalog declaration requires list_command and model_pattern",
        }
    try:
        result = subprocess.run(
            [str(part) for part in command],
            capture_output=True,
            text=True,
            timeout=_CATALOG_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "model_served": False,
            "detail": f"catalog failed to run for model {model!r} — {exc}",
        }
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if result.returncode != 0:
        offered = " | ".join(lines) or "<no catalog output>"
        return {
            "model_served": False,
            "detail": (
                f"catalog exited {result.returncode} for model {model!r}; "
                f"catalog offered: {offered}"
            ),
        }
    matcher = re.compile(str(pattern).replace("{model}", re.escape(model)))
    matched = next((line for line in lines if matcher.search(line)), None)
    if matched is not None:
        return {
            "model_served": True,
            "detail": f"model {model!r} matched catalog line: {matched}",
        }
    offered = " | ".join(lines) or "<no catalog output>"
    return {
        "model_served": False,
        "detail": f"model {model!r} is not served; catalog offered: {offered}",
    }


def _probe_auth(
    backend: Mapping[str, Any],
    *,
    probe_auth: bool,
) -> dict[str, Any]:
    """Run a backend's declared auth check, or explain why it was not run."""
    check = backend.get("auth_check")
    if not check:
        return {"authenticated": None, "detail": "no auth_check declared"}
    if not probe_auth:
        return {"authenticated": None, "detail": "auth_check not run"}
    try:
        result = subprocess.run(
            [str(part) for part in check],
            capture_output=True,
            text=True,
            timeout=_AUTH_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"authenticated": False, "detail": f"auth_check failed to run — {exc}"}
    if result.returncode == 0:
        return {"authenticated": True, "detail": "auth_check exited 0"}
    return {
        "authenticated": False,
        "detail": f"auth_check exited {result.returncode}",
    }


def configured_backends_without_meteredness(
    config: Mapping[str, Any],
) -> list[str]:
    """Return configured backend names lacking a boolean meteredness value."""
    backends = config.get("backends")
    if not isinstance(backends, Mapping):
        return []
    return sorted(
        str(name)
        for name, backend in backends.items()
        if not isinstance(backend, Mapping)
        or not isinstance(backend.get("metered"), bool)
    )


def flight_report(
    project: str | None = None,
    *,
    overrides: Mapping[str, Any] | None = None,
    probe_auth: bool = False,
    portfolio_sources: Mapping[str, Any] | None = None,
    **resolve_kwargs: Any,
) -> dict[str, Any]:
    """Build the whole machine-readable answer: config, provenance, availability.

    The portfolio project key (``*``) selects no project layer and no single
    config to resolve, so it answers with :func:`portfolio_report` instead:
    one row per mounted project, ranked by uncovered critical hours.
    ``portfolio_sources`` is the test seam carrying the mounts, live pointers
    and readers that composition consumes.

    ``flight_unknown_keys`` is the compatibility warning this report exists to
    carry: every key path the running schema does not declare, from any layer
    that contributed. It is a warning rather than a refusal because the config
    is shared by readers of several ages, and ``project`` is passed through as
    the caller gave it.
    """
    if project == PORTFOLIO_PROJECT:
        return {
            "project": PORTFOLIO_PROJECT,
            "portfolio": portfolio_report(**(portfolio_sources or {})),
        }
    resolved = resolve(project, overrides=overrides, **resolve_kwargs)
    return {
        "availability": probe_availability(resolved.config, probe_auth=probe_auth),
        "config": resolved.config,
        "flight_unknown_keys": resolved.unknown_keys,
        "layers": [
            {
                "name": layer.name,
                "path": layer.path,
                "present": layer.present,
                **(
                    {
                        "shadows": [
                            s for s in resolved.shadows if s["layer"] == layer.name
                        ]
                    }
                    if any(s["layer"] == layer.name for s in resolved.shadows)
                    else {}
                ),
            }
            for layer in resolved.layers
        ],
        "project": project,
        "provenance": resolved.provenance,
        "provenance_sources": resolved.provenance_sources,
        "undeclared_meteredness": configured_backends_without_meteredness(
            resolved.config
        ),
        "warnings": list(resolved.warnings),
    }


# ── Portfolio ───────────────────────────────────────────────────────────────

# The cross-project selector, shared with the roadmap's portfolio read: a
# project argument of ``*`` means every mounted project rather than a project
# actually named ``*``.
PORTFOLIO_PROJECT = "*"

# The row keys in fixed order, so the table's columns are one list rather than
# a smaller convention each reader restates.
PORTFOLIO_COLUMNS = (
    "project",
    "pushed_sprint",
    "critical_path",
    "coverage",
    "uncovered_critical_hours",
    "live_width",
    "live_width_by_role",
    "unreconciled_runs",
    "lane_headroom",
    "lane_reading_age_seconds",
)


def _project_roadmap(project: str, docs_dir: Path) -> dict[str, Any]:
    """Build one mounted project's roadmap, restoring each sprint's theme.

    Sprint rows carry membership and progress but not the sprint's theme, and
    the portfolio names the pushed sprint by both. The theme is stamped here,
    where the discovered sprint resources are already in hand, rather than
    re-discovered by every reader that wants one.
    """
    from reckon._store import read_plan
    from reckon.roadmap import build_roadmap
    from reckon.serve import discover_plans

    repo_root = docs_dir.parent
    discovered = discover_plans(docs_dir, project, docs_dir / "state")
    index_data, _index_version = read_plan(project, "index", repo_root)
    project_rows = index_data.get("projects") or []
    roadmap = build_roadmap(
        project,
        list(discovered.get("inventory") or []),
        list(discovered.get("sprints") or []),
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
    themes = {
        str(sprint.get("id")): str(sprint.get("theme") or "")
        for sprint in discovered.get("sprints") or []
        if isinstance(sprint, Mapping) and sprint.get("id")
    }
    for row in roadmap.get("sprints") or []:
        if isinstance(row, dict):
            row.setdefault("theme", themes.get(str(row.get("id")), ""))
    return roadmap


def _project_lane_reading(project: str, docs_dir: Path) -> dict[str, Any]:
    """Report the project's newest lane reading: its headroom and its age.

    Each backend's lane document is read fresh and one row is reported, because
    pairing the newest age with a different reading's headroom would report a
    figure no lane currently reports. A project that declares no readable lane
    document reports ``unknown`` with a null age rather than a stale figure:
    absence of a reading is not a healthy lane.
    """
    try:
        config = resolve(project, checkout_path=docs_dir.parent).config
    except FlightConfigError:
        return {"lane_headroom": "unknown", "lane_reading_age_seconds": None}
    readings = [
        _probe_lane_document(backend)
        for backend in (config.get("backends") or {}).values()
        if isinstance(backend, Mapping)
    ]
    aged = []
    for reading in readings:
        age = reading.get("lane_age_seconds")
        if isinstance(age, (int, float)) and not isinstance(age, bool):
            aged.append((float(age), reading))
    if not aged:
        return {"lane_headroom": "unknown", "lane_reading_age_seconds": None}
    age_seconds, newest = min(aged, key=lambda item: item[0])
    return {
        "lane_headroom": newest.get("lane_headroom", "unknown"),
        "lane_reading_age_seconds": round(age_seconds),
    }


def _path_coverage(
    path_plans: list[str],
    length_hours: float,
    rows: list[dict[str, Any]],
) -> tuple[dict[str, Any], float]:
    """Count the live runs standing on a critical path, and the hours left bare.

    A path plan is covered when at least one run whose process is alive targets
    it. The uncovered fraction of the path's elapsed length is the hours no
    worker currently stands on, which is what ranks one project above another.
    Liveness comes from the pointer's own classification, never from transition
    events: a working run rewrites its manifest only when it finishes, so an
    event-based reading calls a whole live fleet absent.
    """
    live_by_plan: dict[str, list[str]] = {}
    for row in rows:
        if row.get("process_alive") is not True:
            continue
        plan = str(row.get("plan") or "")
        if plan:
            live_by_plan.setdefault(plan, []).append(str(row.get("run_id") or ""))
    total = len(path_plans)
    covered_plans = [plan for plan in path_plans if live_by_plan.get(plan, [])]
    runs = [
        {"run_id": run_id, "plan": plan}
        for plan in path_plans
        for run_id in live_by_plan.get(plan, [])
    ]
    covered_fraction = len(covered_plans) / total if total else 1.0
    coverage = {
        "plans": total,
        "covered_plans": len(covered_plans),
        "covered_fraction": round(covered_fraction, 4),
        "live_runs": len(runs),
        "runs": runs,
    }
    return coverage, round(length_hours * (1.0 - covered_fraction), 3)


def _portfolio_live_rows(
    pointers: Iterable[Mapping[str, Any]],
    classifier: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Classify the live pointers and group the rows by project.

    Classification is the liveness authority, and it is host-aware: a pid is
    meaningful only on the machine that issued it, so a pointer launched
    elsewhere carries its stored answer as unproven rather than having its
    process table read from here. Only the fields the portfolio reads are kept,
    so a caller cannot mistake a row for the classifier's whole answer.
    """
    from reckon.crew import recovery as recovery_module

    classify = classifier or recovery_module.classify_pointer
    grouped: dict[str, list[dict[str, Any]]] = {}
    for pointer in pointers:
        if not isinstance(pointer, Mapping):
            continue
        project = str(pointer.get("project") or "")
        if not project:
            continue
        classified = classify(pointer)
        recorded = pointer.get("closure_disposition")
        disposition = (
            str(recorded.get("kind") or "") if isinstance(recorded, Mapping) else ""
        )
        classification = str(classified.get("classification") or "")
        grouped.setdefault(project, []).append(
            {
                "run_id": str(classified.get("run_id") or ""),
                "plan": str(classified.get("plan") or ""),
                "role": str(pointer.get("role") or ""),
                "classification": classification,
                "process_alive": classified.get("process_alive"),
                # A run whose turn is still open is not awaiting anyone's
                # reconciliation, so it is not counted here; anything else that
                # carries no disposition excusing it — including a run that
                # declared ``still-working`` and has since stopped — is the
                # forgotten work this column exists to surface. The closure
                # drain narrows the same predicate to pointers past their grace
                # window and already finished with; the portfolio reports the
                # whole population, so a pointer still inside its grace window
                # is visible here before the drain would name it.
                "unreconciled": classification != "running"
                and not recovery_module.closure_disposition_valid(
                    disposition, classification
                ),
            }
        )
    return grouped


def _portfolio_row(
    project: str,
    rows: list[dict[str, Any]],
    roadmap: Mapping[str, Any],
    lane: Mapping[str, Any],
) -> dict[str, Any]:
    """Reduce one project's roadmap, live pointers and lane reading to one row."""
    critical = roadmap.get("critical_path")
    critical = critical if isinstance(critical, Mapping) else {}
    path_plans = [str(plan) for plan in (critical.get("plans") or [])]
    length_hours = float(critical.get("length_hours") or 0.0)
    coverage, uncovered_hours = _path_coverage(path_plans, length_hours, rows)
    alive = [row for row in rows if row.get("process_alive") is True]
    by_role: dict[str, int] = {}
    for row in alive:
        role = str(row.get("role") or "") or "unspecified"
        by_role[role] = by_role.get(role, 0) + 1
    pushed_id = str(roadmap.get("active_sprint_id") or "")
    theme = ""
    for sprint in roadmap.get("sprints") or []:
        if isinstance(sprint, Mapping) and str(sprint.get("id")) == pushed_id:
            theme = str(sprint.get("theme") or "")
            break
    return {
        "project": project,
        "pushed_sprint": {"id": pushed_id or None, "theme": theme},
        "critical_path": {
            "plans": path_plans,
            "length_hours": length_hours,
            "length_unit": str(critical.get("length_unit") or "elapsed-hours"),
            "worker_hours": float(critical.get("worker_hours") or 0.0),
            "effort_unit": str(critical.get("effort_unit") or ""),
        },
        "coverage": coverage,
        "uncovered_critical_hours": uncovered_hours,
        "live_width": len(alive),
        "live_width_by_role": dict(sorted(by_role.items())),
        "unreconciled_runs": sum(1 for row in rows if row.get("unreconciled")),
        "lane_headroom": lane.get("lane_headroom", "unknown"),
        "lane_reading_age_seconds": lane.get("lane_reading_age_seconds"),
    }


def _read_roadmap(
    project: str,
    docs_dir: Path,
    reader: Callable[[str, Path], Mapping[str, Any]],
) -> tuple[Mapping[str, Any], str]:
    """Read one project's roadmap, reporting a failure instead of raising it.

    One malformed project must not take the whole table down with it, and a
    silent zero is worse than a named gap, so the refusal text is carried on
    the row and repeated in the report's own ``errors`` list where a reader
    scanning the sort order cannot miss it.
    """
    try:
        return reader(project, docs_dir), ""
    except Exception as exc:  # noqa: BLE001 — a bad project is data, not a crash
        return {}, f"{project}: {type(exc).__name__}: {exc}"


def portfolio_report(
    *,
    mounts: Mapping[str, str | Path] | None = None,
    live_pointers: Iterable[Mapping[str, Any]] | None = None,
    roadmap_reader: Callable[[str, Path], Mapping[str, Any]] | None = None,
    lane_reader: Callable[[str, Path], Mapping[str, Any]] | None = None,
    classifier: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compose one row per mounted project, ranked by uncovered critical hours.

    Rows sort by the pushed sprint's uncovered critical hours descending, so
    the project whose critical path has the most bare hours sits first. The
    figures are read from the roadmap, the live pointers and each project's own
    lane reading; nothing is derived from a transition event, and no state file
    is added.
    """
    mounted = mounted_project_docs() if mounts is None else mounts
    if live_pointers is None:
        from reckon.crew.runs import list_live

        live_pointers = list_live()
    read_roadmap = roadmap_reader or _project_roadmap
    read_lane = lane_reader or _project_lane_reading
    grouped = _portfolio_live_rows(live_pointers, classifier=classifier)
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for project in sorted(mounted):
        docs_dir = Path(mounted[project])
        roadmap, roadmap_error = _read_roadmap(project, docs_dir, read_roadmap)
        if roadmap_error:
            errors.append(roadmap_error)
            rows.append(
                {
                    "project": project,
                    "error": roadmap_error,
                    "uncovered_critical_hours": None,
                }
            )
            continue
        rows.append(
            _portfolio_row(
                project,
                grouped.get(project, []),
                roadmap,
                read_lane(project, docs_dir),
            )
        )
    rows.sort(
        key=lambda row: (
            row["uncovered_critical_hours"] is None,
            -(row["uncovered_critical_hours"] or 0.0),
            row["project"],
        )
    )
    return {
        "projects": len(rows),
        "columns": list(PORTFOLIO_COLUMNS),
        "errors": errors,
        "live_width": sum(int(row.get("live_width") or 0) for row in rows),
        "unreconciled_runs": sum(
            int(row.get("unreconciled_runs") or 0) for row in rows
        ),
        "uncovered_critical_hours": round(
            sum(float(row["uncovered_critical_hours"] or 0.0) for row in rows), 3
        ),
        "rows": rows,
    }


def parse_overrides(pairs: Iterable[str]) -> dict[str, Any]:
    """Turn ``dotted.key=value`` strings into a nested override layer.

    Values are parsed as YAML scalars so that ``session_reuse=true`` is a
    boolean rather than a string the schema would reject.
    """
    yaml = _require_yaml()
    overrides: dict[str, Any] = {}
    for pair in pairs:
        key, sep, raw = pair.partition("=")
        if not sep or not key.strip():
            raise FlightConfigError(
                "<override>", pair, "must be written as dotted.key=value"
            )
        try:
            value = yaml.safe_load(raw)
        except yaml.YAMLError as exc:
            raise FlightConfigError(
                "<override>", key, f"unparsable value — {exc}"
            ) from exc
        cursor = overrides
        parts = [part for part in key.strip().split(".") if part]
        for part in parts[:-1]:
            nxt = cursor.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                cursor[part] = nxt
            cursor = nxt
        cursor[parts[-1]] = value
    return overrides
