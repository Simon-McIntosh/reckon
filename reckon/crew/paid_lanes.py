"""Publish each account's metered headroom as one document a pre-flight reads.

Headroom for a paid backend can come from records that disagree and age while
the backend is idle. The local lane already publishes its own position in
``lane.json``; this module gives the metered accounts the same treatment: one
document, refreshed on its own clock, carrying each window's utilisation,
reset time, burn multiple, projected exhaustion, source and observation time.
An old subscription reading triggers the existing account probe. Its attempt
is published before the probe runs, so a restart cannot repeatedly spend the
same account read inside the staleness horizon.

**One document, one entry per account.** Each entry reconciles the sources that
reported for that account by recency, per window, and names the source it used.
The reconciliation is per window rather than per account because the sources
carry different windows: a rollout receipt reports the week alone on this
workstation, and letting the freshest reading speak for every window at once
would blank a five-hour clock the older receipt had already measured. Per-window
resolution is also what keeps one failed precondition from turning every field
``unknown`` -- the two windows are resolved independently.

**Absence of a reading is not a position.** A window no source resolved reports
``state: "unknown"`` with every figure ``None`` and never a ``0.0``, which
cannot be told apart from a measured empty window. A window whose own observation
is older than the staleness horizon keeps its figure and is marked ``stale:
true`` -- stale alone, so a fresh sibling window is not dragged down with it.

The reader of this document is the pre-flight, which reconstructs one window
reading per account from it and paces each declared group from those readings.

The command writes the document atomically, because a reader that opens it while
it is half-written would read a truncated account list as a real absence:
``python -m reckon.crew.paid_lanes --once``.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from reckon import service
from reckon._store import write_json_atomically
from reckon._timestamps import parse_utc
from reckon.crew import window_reading
from reckon.node_exclusive_lock import exclusive_lock
from reckon.service import (
    systemd_user_dir,  # noqa: F401 - re-exported: the unit directory resolves in reckon.service
)

#: The windows the document carries, in the order a reader expects them.
PERIODS = window_reading.PERIODS

#: The length of each named window in hours, used to place it in its own period
#: so a burn multiple and a projected exhaustion can be derived. A period the
#: provider reports that is not named here is still carried, with its derived
#: figures withheld rather than guessed.
WINDOW_HOURS = {"five_hour": 5.0, "seven_day": 168.0}

#: A window figure older than this is reported stale for that window alone. The
#: horizon is generous because a metered stream reports only a few times a day;
#: the point is to mark a figure no reader can trust as current, not to demand a
#: fresh one on every read.
DEFAULT_STALE_SECONDS = 3600.0

#: Where the document lands when no path is configured or supplied. The
#: ``public`` tree is what the docs server and peer sessions read.
DEFAULT_DOCUMENT_PATH = "~/public/reckon/paid-lanes.json"

#: The document's filename under the crew home when ``RECKON_HOME`` names a tree.
#: Whatever the caller isolates through ``RECKON_HOME`` reads and writes the one
#: document at this name, so a publisher and a reader resolve the same file.
DOCUMENT_NAME = "paid-lanes.json"

#: The environment variable naming the crew home an isolated run reads and writes.
RECKON_HOME_ENV = "RECKON_HOME"

#: The environment variable that overrides the published path, so a deployment
#: can point every reader at one document without editing code.
DOCUMENT_ENV = "RECKON_PAID_LANES_DOCUMENT"

# The local service publishes this document independently of the metered
# account timer.  The override exists so an isolated publisher can read a
# fixture without consulting the operator's live lane.
LOCAL_LANE_DOCUMENT_PATH = "~/public/imas-ambix/lane.json"
LOCAL_LANE_DOCUMENT_ENV = "RECKON_LOCAL_LANE_DOCUMENT"

#: The user units the refresh deployment installs. The service publishes the
#: document once; the timer activates that service on its own clock so no
#: dispatch or pre-flight has to be the thing that refreshes it.
SERVICE_NAME = "reckon-paid-lanes.service"
TIMER_NAME = "reckon-paid-lanes.timer"

#: The refresh cadence, expressed in the timer's own directives so the document
#: is republished a minute after boot and every five minutes of timer activity.
BOOT_DELAY = "1min"
REFRESH_INTERVAL = "5min"

#: How many refresh intervals a published reading stays usable for. The document
#: is republished on the timer's clock, so a reading is trusted for a small
#: multiple of that interval: long enough to serve between two refreshes, short
#: enough that a publisher which has stalled is noticed within a few cadences.
SHELF_LIFE_INTERVALS = 2

#: The seconds each systemd time-span suffix stands for, so the module reads its
#: own refresh cadence once and derives from it rather than restating a figure.
#: A bare number is seconds, as it is for systemd itself.
_INTERVAL_UNIT_SECONDS = {
    "": 1.0,
    "s": 1.0,
    "sec": 1.0,
    "min": 60.0,
    "h": 3600.0,
    "hour": 3600.0,
    "d": 86400.0,
}

#: What the publish service waits for before it runs: it reads providers over
#: the network and serves a document a pre-flight reads, so it follows the
#: network target. The retention sweep's service passes no ordering directive
#: because it only touches the local crew home.
SERVICE_AFTER = "network.target"

#: The environment variable carrying the tool path the probes resolve through.
#: A unit started by the manager inherits none of the installing shell's
#: environment, so the account probes must be handed the invoking user's path
#: explicitly or they cannot launch the tool they probe with.
PATH_ENV = "PATH"

#: The phrase the probe funnel uses when the tool it launches could not be
#: started at all -- the process never started, so nothing was measured. The
#: funnel folds every failure into one reason string, so the publisher
#: classifies the recorded reason instead of launching again to find out.
LAUNCH_FAILURE_PREFIX = "account-limit read failed to run"

OBSERVED = "observed"
UNKNOWN = "unknown"


def refresh_interval_seconds(interval: str | None = None) -> float:
    """The refresh cadence's length in seconds.

    The argument defaults to ``None`` rather than to ``REFRESH_INTERVAL``, and
    the module's own constant is read here at call time, so a caller that patches
    the cadence sees the shelf life move with it.
    """
    span = (REFRESH_INTERVAL if interval is None else interval).strip()
    index = 0
    while index < len(span) and (span[index].isdigit() or span[index] == "."):
        index += 1
    number, unit = span[:index], span[index:].strip().lower()
    if unit not in _INTERVAL_UNIT_SECONDS:
        accepted = ", ".join(name for name in sorted(_INTERVAL_UNIT_SECONDS) if name)
        raise ValueError(
            f"unknown refresh interval unit {unit!r} in {span!r}; accepted units "
            f"are {accepted}; a bare number means seconds"
        )
    return float(number or 0.0) * _INTERVAL_UNIT_SECONDS[unit]


def suggested_shelf_life_seconds(interval: str | None = None) -> float:
    """How long the document's own readings stay usable, from its cadence.

    The document is republished every ``REFRESH_INTERVAL``, so a reading is
    trusted for ``SHELF_LIFE_INTERVALS`` of those intervals rather than for a
    second figure written down beside the cadence. A reading served between two
    refreshes is therefore not marked stale the moment it is read, and a
    publisher which has stopped is noticed within a few cadences.
    """
    return refresh_interval_seconds(interval) * SHELF_LIFE_INTERVALS


#: What ``--help`` and ``-h`` print. Asking what the command does must never be
#: the same act as running it, so the text is emitted and the run stops here.
USAGE = """\
usage: python -m reckon.crew.paid_lanes [--once] [--path PATH]
       [--project PROJECT] [--checkout-path PATH] [--install-timer]

Compose the metered-backend headroom document, one entry per account, and
write it atomically. Stale subscription readings are refreshed from the
existing account probe. The document is what pre-flight reads between dispatches.

options:
  --once                 publish the document one time and exit (the default)
  --path PATH            write to PATH instead of the default location
  --project PROJECT      read accounts from PROJECT's resolved flight config
  --checkout-path PATH   resolve PROJECT's config relative to PATH
  --install-timer        install the user timer that republishes the document
                         every five minutes, then exit without publishing
  -h, --help             print this message and exit without publishing
"""


@dataclass(frozen=True, slots=True)
class Candidate:
    """One source's reading for one account, with the source named."""

    source: str
    reading: window_reading.WindowReading


def local_lane_path(path: str | Path | None = None) -> Path:
    """Resolve the local-lane telemetry document."""
    if path is not None:
        return Path(path).expanduser()
    override = os.environ.get(LOCAL_LANE_DOCUMENT_ENV)
    return Path(override or LOCAL_LANE_DOCUMENT_PATH).expanduser()


def read_local_lane(
    path: str | Path | None = None,
    *,
    moment: datetime | None = None,
    stale_seconds: float = DEFAULT_STALE_SECONDS,
) -> dict[str, Any]:
    """Read the local lane's published occupancy and mark an old sample stale."""
    now = moment or datetime.now(tz=UTC)
    try:
        with local_lane_path(path).open(encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        payload = None
    if not isinstance(payload, Mapping):
        return {"state": UNKNOWN, "observed_at": None, "stale": False}
    observed = _parse_stamp(payload.get("observed_at"))
    if observed is None:
        return {"state": UNKNOWN, "observed_at": None, "stale": False}
    gate = payload.get("router_generation_gate")
    gate = gate if isinstance(gate, Mapping) else {}
    age = (now - observed).total_seconds()
    shelf_life = payload.get("suggested_shelf_life_seconds")
    if isinstance(shelf_life, bool) or not isinstance(shelf_life, (int, float)):
        shelf_life = stale_seconds
    return {
        "state": str(payload.get("state") or "measured"),
        "running": payload.get("running"),
        "ceiling": payload.get("concurrent_requests"),
        "headroom": payload.get("headroom"),
        "gate_width": gate.get("width"),
        "in_flight": gate.get("in_flight"),
        "waiting": payload.get("waiting"),
        "gate_waiting": gate.get("waiting"),
        "kv_occupancy": payload.get("kv_occupancy"),
        "prefix_hit_rate": payload.get("prefix_hit_rate"),
        "observed_at": observed.isoformat(),
        "age_seconds": age,
        "stale": age > float(shelf_life),
    }


def document_path(path: str | Path | None = None) -> Path:
    """Resolve the published document through one rule for reader and writer.

    Order: the explicit argument, then the ``DOCUMENT_ENV`` override, then the
    document under the crew home when ``RECKON_HOME`` names one, then the
    default location. The crew home is what a caller isolates to run against its
    own tree, so both the publisher and every reader resolve the isolated
    document rather than the operator's real home; a fallback that consulted
    ``HOME`` alone would make an isolated run publish to one file and read
    another. Both the publishing command and the pre-flight reach the document
    through this one function, so there is no second rule to drift from it.
    """
    if path is not None:
        return Path(path).expanduser()
    override = os.environ.get(DOCUMENT_ENV)
    if override:
        return Path(override).expanduser()
    home = os.environ.get(RECKON_HOME_ENV)
    if home:
        return Path(home).expanduser() / DOCUMENT_NAME
    return Path(DEFAULT_DOCUMENT_PATH).expanduser()


def _parse_stamp(value: Any) -> datetime | None:
    """A usable UTC instant from an ISO string, else ``None``.

    A stamp without a zone is read as UTC, matching the stream reader: reading
    one as local would invert a statement about how old a reading is.
    """
    if not isinstance(value, str):
        return None
    return parse_utc(value)


def _derived(
    period: str, utilisation: float, resets: datetime | None, *, moment: datetime
) -> tuple[float | None, str | None]:
    """A window's burn multiple and projected exhaustion, from its own clocks.

    The burn multiple is the fraction spent over the fraction of the window
    elapsed, so ``1.0`` is exactly on pace and a higher figure is a window
    draining faster than it refills. The projected exhaustion is the instant the
    window reaches ``1.0`` at that burn. Both need the window to have begun and
    something to have been spent, so an unreadable reset, a spent-nothing window
    and a window that has not opened yet all withhold both rather than invent one.
    """
    total = WINDOW_HOURS.get(period)
    if total is None or resets is None or utilisation <= 0.0:
        return None, None
    elapsed_hours = total - (resets - moment).total_seconds() / 3600.0
    if elapsed_hours <= 0.0:
        return None, None
    burn = utilisation / (elapsed_hours / total)
    hours_to_exhaust = (1.0 - utilisation) * elapsed_hours / utilisation
    exhausts_at = moment + timedelta(hours=hours_to_exhaust)
    return burn, exhausts_at.isoformat()


def _window_block(
    period: str,
    candidate: Candidate,
    figure: window_reading.WindowFigure,
    *,
    moment: datetime,
    stale_seconds: float,
) -> dict[str, Any]:
    """One window of one account as the document publishes it."""
    observed_at = figure.observed_at
    if observed_at is None:  # the caller resolves only dated figures
        return _unknown_window(period)
    age = (moment - observed_at).total_seconds()
    burn, exhaustion = _derived(
        period, float(figure.utilisation), _parse_stamp(figure.resets_at), moment=moment
    )
    return {
        "period": period,
        "state": OBSERVED,
        "utilisation": float(figure.utilisation),
        "resets_at": figure.resets_at,
        "burn_multiple": burn,
        "projected_exhaustion": exhaustion,
        "source": candidate.source,
        "observed_at": observed_at.isoformat(),
        "age_seconds": age,
        "stale": age > stale_seconds,
    }


def _unknown_window(period: str) -> dict[str, Any]:
    """A window no source resolved: an explicit absence, never a zero."""
    return {
        "period": period,
        "state": UNKNOWN,
        "utilisation": None,
        "resets_at": None,
        "burn_multiple": None,
        "projected_exhaustion": None,
        "source": None,
        "observed_at": None,
        "age_seconds": None,
        "stale": False,
    }


def account_entry(
    account: str,
    candidates: Iterable[Candidate],
    *,
    moment: datetime,
    stale_seconds: float = DEFAULT_STALE_SECONDS,
) -> dict[str, Any]:
    """One account's entry, reconciling its sources per window by recency.

    Each window is resolved independently: among the candidates that carried it
    with a usable observation time, the newest speaks and its source is named. A
    window no candidate resolved is ``unknown`` while its sibling is observed,
    which is the point of resolving per window rather than per account.
    """
    ordered = list(candidates)
    periods = list(PERIODS)
    for candidate in ordered:
        for figure in candidate.reading.figures:
            if figure.period not in periods:
                periods.append(figure.period)
    windows: dict[str, Any] = {}
    freshest: tuple[datetime, Candidate] | None = None
    for period in periods:
        best: tuple[datetime, Candidate, window_reading.WindowFigure] | None = None
        for candidate in ordered:
            figure = candidate.reading.figure(period)
            if figure is None or figure.observed_at is None:
                continue
            if best is None or figure.observed_at > best[0]:
                best = (figure.observed_at, candidate, figure)
        if best is None:
            windows[period] = _unknown_window(period)
            continue
        when, candidate, figure = best
        windows[period] = _window_block(
            period, candidate, figure, moment=moment, stale_seconds=stale_seconds
        )
        if freshest is None or when > freshest[0]:
            freshest = (when, candidate)
    return {
        "account": account,
        "state": (
            OBSERVED
            if any(block["state"] == OBSERVED for block in windows.values())
            else UNKNOWN
        ),
        "source": None if freshest is None else freshest[1].source,
        "observed_at": None if freshest is None else freshest[0].isoformat(),
        "windows": windows,
    }


def _candidate(
    item: Candidate | tuple[str, window_reading.WindowReading],
) -> Candidate:
    """Coerce a caller's ``(source, reading)`` pair into a candidate."""
    if isinstance(item, Candidate):
        return item
    source, reading = item
    return Candidate(source=str(source), reading=reading)


def compose_document(
    accounts: Iterable[str],
    *,
    sources: Mapping[
        str, Iterable[Candidate | tuple[str, window_reading.WindowReading]]
    ]
    | None = None,
    reader: Callable[
        [str], Iterable[Candidate | tuple[str, window_reading.WindowReading]]
    ]
    | None = None,
    moment: datetime | None = None,
    stale_seconds: float = DEFAULT_STALE_SECONDS,
    local_lane: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose the one published document, one entry per account.

    ``sources`` maps an account to the candidates that reported for it; ``reader``
    is a per-account callable used for any account ``sources`` does not name,
    which is how the command supplies the production gatherer and a test supplies
    one account at a time.
    """
    now = moment or datetime.now(tz=UTC)
    supplied = sources or {}
    entries: dict[str, Any] = {}
    for account in accounts:
        raw = supplied.get(account)
        if raw is None and reader is not None:
            raw = reader(account)
        candidates = [_candidate(item) for item in (raw or ())]
        entries[account] = account_entry(
            account, candidates, moment=now, stale_seconds=stale_seconds
        )
    return {
        "document": "paid-lanes",
        "generated_by": "reckon.crew.paid_lanes",
        "observed_at": now.isoformat(),
        "suggested_shelf_life_seconds": suggested_shelf_life_seconds(),
        "accounts": entries,
        "local_lane": dict(local_lane or {"state": UNKNOWN}),
    }


def document_windows(
    document: Mapping[str, Any] | None, *, moment: datetime | None = None
) -> dict[str, window_reading.WindowReading]:
    """Rebuild one window reading per account from a published document.

    Only observed windows compete; an ``unknown`` window contributes no figure,
    so a document that resolves nothing yields an empty mapping rather than a
    reading that would be mistaken for a measured position. Each window's own
    observation time is carried through, so a downstream reader sees the same
    age the document reported.
    """
    if not isinstance(document, Mapping):
        return {}
    accounts = document.get("accounts")
    if not isinstance(accounts, Mapping):
        return {}
    windows: dict[str, window_reading.WindowReading] = {}
    for account, entry in accounts.items():
        if not isinstance(entry, Mapping):
            continue
        blocks = entry.get("windows")
        if not isinstance(blocks, Mapping):
            continue
        figures: list[window_reading.WindowFigure] = []
        for period, block in blocks.items():
            if not isinstance(block, Mapping) or block.get("state") != OBSERVED:
                continue
            utilisation = block.get("utilisation")
            observed = _parse_stamp(block.get("observed_at"))
            if utilisation is None or observed is None:
                continue
            age = block.get("age_seconds")
            figures.append(
                window_reading.WindowFigure(
                    period=str(period),
                    utilisation=float(utilisation),
                    observed_at=observed,
                    age_seconds=None if age is None else float(age),
                    resets_at=(
                        block.get("resets_at")
                        if isinstance(block.get("resets_at"), str)
                        else None
                    ),
                )
            )
        if not figures:
            continue
        newest = max(figure.observed_at for figure in figures)
        windows[str(account)] = window_reading.WindowReading(
            figures=tuple(figures),
            observed_at=newest,
            age_seconds=(
                (moment - newest).total_seconds()
                if moment is not None
                else max(figure.age_seconds or 0.0 for figure in figures)
            ),
        )
    return windows


def read_document(path: str | Path | None = None) -> dict[str, Any] | None:
    """Load the published document, or ``None`` when there is none to read.

    An absent or unreadable file is reported as no document rather than raising:
    a reader that could not reach the document falls back to what it already has
    recorded, rather than failing the wave.
    """
    resolved = document_path(path)
    try:
        with resolved.open(encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, Mapping) else None


def write_document_atomically(
    document: Mapping[str, Any], path: str | Path | None = None
) -> Path:
    """Write the document to ``path`` in one indivisible step.

    A reader may open the document at any moment, and a plain write would let it
    read a truncated file whose missing accounts look like real absences. The
    write lands in a sibling temporary file and is renamed into place, so a
    reader sees either the previous document or the new one, never a half one.
    """
    resolved = document_path(path)
    write_json_atomically(
        resolved,
        document,
        indent=2,
        sort_keys=False,
        mode=0o600,
        fsync=False,
        create_parents=True,
    )
    return resolved


def probe_failed_to_launch(failure: Any) -> bool:
    """Whether a recorded probe failure was its tool failing to launch.

    A tool that could not be launched is an environment fault rather than a
    reading of the account: the probe measured nothing, and the fault can be
    repaired in a minute. Such a failure is therefore not allowed to suppress
    the next pass, so a repaired environment shows on the next refresh instead
    of a full staleness horizon later.
    """
    return isinstance(failure, str) and failure.startswith(LAUNCH_FAILURE_PREFIX)


def _recent_attempt_suppresses(probe: Mapping[str, Any], *, now: datetime) -> bool:
    """Whether a recorded probe attempt is recent enough to skip this pass.

    The guard bounds how often one account is read, so a provider is not
    hammered between refreshes. A recorded launch failure is exempt: it names
    nothing about the account, and re-launching costs the one instant it takes
    the process to fail to start.
    """
    if probe_failed_to_launch(probe.get("failure")):
        return False
    stamp = _parse_stamp(probe.get("attempted_at"))
    return stamp is not None and (now - stamp).total_seconds() < DEFAULT_STALE_SECONDS


def _previous_probe_candidates(
    previous: Mapping[str, Any] | None,
) -> dict[str, list[Candidate]]:
    """Keep successful account observations when old rollouts are republished."""
    readings = document_windows(previous)
    accounts = previous.get("accounts", {}) if isinstance(previous, Mapping) else {}
    retained: dict[str, list[Candidate]] = {}
    for account, reading in readings.items():
        entry = accounts.get(account, {})
        blocks = entry.get("windows", {}) if isinstance(entry, Mapping) else {}
        for source in ("probe", "reserved-probe"):
            figures = tuple(
                figure
                for figure in reading.figures
                if isinstance(blocks.get(figure.period), Mapping)
                and blocks[figure.period].get("source") == source
            )
            if figures:
                retained.setdefault(account, []).append(
                    Candidate(source, window_reading.WindowReading(figures=figures))
                )
    return retained


_PROBE_TAIL_CHARS = 2000


def _probe_stream_tail(completed: subprocess.CompletedProcess[str]) -> str:
    """The child's own last words, so a probe failure names its reason.

    The exit status alone cannot tell a model the account is not served from a
    lapsed login from a crashed child, and the stream carrying that reason is
    otherwise discarded with the process. A bounded tail keeps the published
    failure readable while still naming the cause the harness reported.
    """
    stream = (completed.stdout or "") + (completed.stderr or "")
    tail = stream.strip()
    if not tail:
        return ""
    if len(tail) > _PROBE_TAIL_CHARS:
        tail = "…" + tail[-_PROBE_TAIL_CHARS:]
    return f": {tail}"


def _run_reserved_probe(backend: Mapping[str, Any], root: Path) -> str:
    """Make one tool-free, short subscription request and return its stream."""
    if backend.get("launch") != "cli" or not backend.get("command"):
        return ""
    argv = [
        str(backend["command"]),
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
        "--max-budget-usd",
        "0.05",
    ]
    if backend.get("model"):
        argv.extend(("--model", str(backend["model"])))
    argv.extend(("--tools", ""))
    completed = subprocess.run(
        argv,
        input="Reply with OK.",
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
        cwd=root,
    )
    if completed.returncode != 0:
        raise OSError(
            f"reserved window probe exited {completed.returncode}"
            f"{_probe_stream_tail(completed)}"
        )
    return completed.stdout


def refresh_reserved_window(
    config: Mapping[str, Any],
    account: str,
    backend: Mapping[str, Any],
    *,
    root: Path,
    path: str | Path | None = None,
    moment: datetime | None = None,
    runner: Callable[[Mapping[str, Any], Path], str] | None = None,
) -> bool:
    """Probe a missing five-hour window once per account per document shelf life.

    The lock and the attempted-at claim precede the request. A failed or
    interrupted request therefore cannot make concurrent picks send another.
    A successful event is published in the document the budget view already
    reads; a missing event leaves the lane's window unknown.
    """
    from reckon import _backends

    now = moment or datetime.now(tz=UTC)
    target = document_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(target.with_name(target.name + ".lock")):
        document = read_document(target)
        if not isinstance(document, dict) or not isinstance(
            document.get("accounts"), Mapping
        ):
            document = compose_document(
                config.get("backends") or (),
                moment=now,
                local_lane={"state": UNKNOWN},
            )
        accounts = document["accounts"]
        previous_entry = accounts.get(account)
        entry = dict(
            previous_entry
            if isinstance(previous_entry, Mapping)
            else account_entry(account, (), moment=now)
        )
        windows = entry.get("windows")
        windows = windows if isinstance(windows, Mapping) else {}
        shelf = document.get("suggested_shelf_life_seconds")
        if isinstance(shelf, bool) or not isinstance(shelf, (int, float)) or shelf <= 0:
            shelf = suggested_shelf_life_seconds()
        five = windows.get("five_hour") or {}
        observed = _parse_stamp(five.get("observed_at"))
        reset = _parse_stamp(five.get("resets_at"))
        utilisation = five.get("utilisation")
        if (
            five.get("state") == OBSERVED
            and observed is not None
            and reset is not None
            and reset > now
            and isinstance(utilisation, (int, float))
            and not isinstance(utilisation, bool)
            and 0 <= utilisation <= 1
            and (now - observed).total_seconds() <= shelf
        ):
            return False
        prior = entry.get("reserved_probe")
        prior = prior if isinstance(prior, Mapping) else {}
        attempted = _parse_stamp(prior.get("attempted_at"))
        if attempted is not None and (now - attempted).total_seconds() < shelf:
            return False
        entry["reserved_probe"] = {
            "attempted_at": now.isoformat(),
            "failure": "probe interrupted before its window was published",
        }
        accounts[account] = entry
        write_document_atomically(document, target)
        try:
            stream = (runner or _run_reserved_probe)(backend, root)
            if not isinstance(stream, str):
                entry["reserved_probe"]["failure"] = (
                    "reserved probe did not return a stream"
                )
                accounts[account] = entry
                write_document_atomically(document, target)
                return False
            events, _malformed = _backends.parse_events(stream.splitlines())
            # A direct request is observed no earlier than its start. Supply
            # that conservative stamp when the event has no timestamp of its own.
            for event in events:
                if event.get("type") == "rate_limit_event":
                    event.setdefault("timestamp", now.isoformat())
            reading = window_reading.read_windows(events, now=now)
            figure = reading.figure("five_hour")
            reset = _parse_stamp(figure.resets_at) if figure is not None else None
            statuses = [
                event.get("rate_limit_info", {}).get("status")
                for event in events
                if event.get("type") == "rate_limit_event"
                and isinstance(event.get("rate_limit_info"), Mapping)
            ]
            if (
                figure is None
                or not 0.0 <= figure.utilisation <= 1.0
                or reset is None
                or reset <= now
                or not statuses
                or statuses[-1] not in {"allowed", "allowed_warning"}
            ):
                entry["reserved_probe"]["failure"] = (
                    reading.reason or "probe did not serve a usable five-hour window"
                )
            else:
                updated = account_entry(
                    account, (Candidate("reserved-probe", reading),), moment=now
                )
                for period, block in windows.items():
                    if (
                        period not in updated["windows"]
                        or updated["windows"][period]["state"] != OBSERVED
                    ):
                        updated["windows"][period] = block
                updated["reserved_probe"] = {
                    "attempted_at": now.isoformat(),
                    "failure": None,
                }
                accounts[account] = updated
                write_document_atomically(document, target)
                return True
        except (OSError, TypeError, ValueError, subprocess.SubprocessError) as exc:
            entry["reserved_probe"]["failure"] = f"{type(exc).__name__}: {exc}"
        accounts[account] = entry
        write_document_atomically(document, target)
        return False


def _probe_reading(
    block: Mapping[str, Any], moment: datetime
) -> window_reading.WindowReading:
    """Translate the existing account probe's measured windows for publication."""
    if block.get("headroom") != "known":
        return window_reading.WindowReading(
            reason=str(block.get("detail") or "probe failed")
        )
    raw = block.get("quota_windows")
    rows = raw.values() if isinstance(raw, Mapping) else ()
    if not raw:
        rows = (block,)
    figures = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        minutes = row.get("window_minutes", row.get("rate_limit_period_minutes"))
        used = row.get("used_percent", row.get("utilisation_pct"))
        if (
            isinstance(minutes, bool)
            or not isinstance(minutes, (int, float))
            or not float(minutes).is_integer()
            or isinstance(used, bool)
            or not isinstance(used, (int, float))
        ):
            continue
        period = {300: "five_hour", 10080: "seven_day"}.get(int(minutes), "primary")
        figures.append(
            window_reading.WindowFigure(
                period=period,
                utilisation=float(used) / 100.0,
                observed_at=moment,
                age_seconds=0.0,
                resets_at=row.get("resets_at"),
                window_minutes=int(minutes),
            )
        )
    return window_reading.WindowReading(
        figures=tuple(figures),
        observed_at=moment if figures else None,
        reason="" if figures else "account probe returned no usable window",
    )


def publish_document(
    config: Mapping[str, Any],
    sources: Mapping[str, Iterable[Candidate]],
    *,
    path: str | Path | None = None,
    moment: datetime | None = None,
    probe_runner: Callable[[Any], Mapping[str, Any] | None] | None = None,
    local_lane: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Publish recorded readings, probing stale subscription accounts once per horizon."""
    from reckon import _backends

    now = moment or datetime.now(tz=UTC)
    backends = config.get("backends") or {}
    target = document_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(target.with_name(target.name + ".lock")):
        previous = read_document(target)
        retained = _previous_probe_candidates(previous)
        gathered = {
            name: [*sources.get(name, ()), *retained.get(name, ())] for name in backends
        }
        document = compose_document(
            backends,
            sources=gathered,
            moment=now,
            local_lane=local_lane
            if local_lane is not None
            else read_local_lane(moment=now),
        )
        old_entries = (
            previous.get("accounts", {}) if isinstance(previous, Mapping) else {}
        )
        for name, entry in document["accounts"].items():
            old = old_entries.get(name)
            if isinstance(old, Mapping) and isinstance(
                old.get("reserved_probe"), Mapping
            ):
                entry["reserved_probe"] = dict(old["reserved_probe"])
        groups: dict[str, list[str]] = {}
        for name, settings in backends.items():
            if isinstance(settings, Mapping) and settings.get("budget_check"):
                group = str(settings.get("budget_group") or name)
                groups.setdefault(group, []).append(name)
        for members in groups.values():
            member_windows = {
                name: document["accounts"][name]["windows"] for name in members
            }
            stale = any(
                block.get("stale")
                for windows in member_windows.values()
                for block in windows.values()
            )
            if not stale:
                # A window nobody has ever observed cannot go stale, so an
                # account whose windows all read unknown would never be read
                # again — it could only leave that state through a read the
                # gate declines to make. Unknown is therefore itself a reason
                # to probe. The recent guard below still bounds the retries, so
                # this cannot become a storm.
                stale = any(
                    windows
                    and all(block.get("state") == UNKNOWN for block in windows.values())
                    for windows in member_windows.values()
                )
            prior_probes = [
                old_entries.get(name, {}).get("probe")
                for name in members
                if isinstance(old_entries.get(name), Mapping)
            ]
            recent = any(
                _recent_attempt_suppresses(probe, now=now)
                for probe in prior_probes
                if isinstance(probe, Mapping)
            )
            prior = next(
                (
                    old_entries[name]["probe"]
                    for name in members
                    if isinstance(old_entries.get(name), Mapping)
                    and isinstance(old_entries[name].get("probe"), Mapping)
                ),
                None,
            )
            if not stale or recent:
                if prior is not None:
                    for name in members:
                        document["accounts"][name]["probe"] = dict(prior)
                continue
            claim = {
                "attempted_at": now.isoformat(),
                "failure": "probe interrupted before a reading was published",
            }
            for name in members:
                document["accounts"][name]["probe"] = dict(claim)
            write_document_atomically(document, target)
            name = members[0]
            block = _backends.probe_budget(
                backend_name=name,
                backend=backends[name],
                runner=probe_runner,
                now=now,
            )
            reading = _probe_reading(block, now)
            if reading.known:
                for member in members:
                    gathered[member].append(Candidate("probe", reading))
                    document["accounts"][member] = account_entry(
                        member, gathered[member], moment=now
                    )
                    document["accounts"][member]["probe"] = {
                        "attempted_at": now.isoformat(),
                        "failure": None,
                    }
            else:
                for member in members:
                    document["accounts"][member]["probe"]["failure"] = reading.reason
        write_document_atomically(document, target)
    return document


def gather_sources(
    accounts: Iterable[str],
    *,
    project: str | None = None,
    root: str | Path | None = None,
    moment: datetime | None = None,
    records: Iterable[Mapping[str, Any]] | None = None,
    pointers: Iterable[Mapping[str, Any]] | None = None,
    rollouts: Callable[[str], object] | None = None,
    rollout_root: str | Path | None = None,
) -> dict[str, list[Candidate]]:
    """Gather each account's candidate readings from the three recorded homes.

    The homes are the ones the pre-flight already reads: a run's committed (or
    live) ``lane_receipt``, the session rollout of an in-flight run, and the
    stream a served run reported its windows on. Each is returned as a named
    candidate so the document can say which source it used -- a thing a single
    reconciled reading could not say.
    """
    from reckon import budget, crew, ledger
    from reckon.crew import rollout as rollout_module
    from reckon.crew import runs as crew_runs

    now = moment or datetime.now(tz=UTC)
    if records is not None:
        rows = list(records)
    elif project:
        rows = list(ledger.runs(project, root))
    else:
        rows = []
    if pointers is None:
        live = [
            record
            for record in crew.list_live()
            if project is None or str(record.get("project") or "") == project
        ]
    else:
        live = list(pointers)
    wanted = set(accounts)
    by_account: dict[str, list[Candidate]] = {name: [] for name in wanted}

    receipts: dict[str, tuple[datetime, Mapping[str, Any]]] = {}
    runs_by_account: dict[str, list[tuple[str, str]]] = {}
    sessions: dict[str, tuple[str, str, datetime]] = {}
    for row in [*rows, *(record for record in live if isinstance(record, Mapping))]:
        if not isinstance(row, Mapping):
            continue
        name = budget._run_backend(row)
        if name not in wanted:
            continue
        run_id = str(row.get("run_id") or "").strip()
        if run_id:
            runs_by_account.setdefault(name, []).append(
                (budget._run_order(row), run_id)
            )
        receipt = row.get("lane_receipt")
        if isinstance(receipt, Mapping):
            observed = budget._parse_stamp(receipt.get("observed_at"))
            if observed is not None and (
                name not in receipts or observed > receipts[name][0]
            ):
                receipts[name] = (observed, receipt)
    for record in live:
        if not isinstance(record, Mapping):
            continue
        name = budget._run_backend(record)
        if name not in wanted:
            continue
        session_id = str(record.get("session_id") or "").strip()
        observed = budget._run_observed_at(record)
        if not session_id or observed is None:
            continue
        order = budget._run_order(record)
        if name not in sessions or order > sessions[name][0]:
            sessions[name] = (order, session_id, observed)

    for name in sorted(wanted):
        receipt = receipts.get(name)
        if receipt is not None:
            reading = budget._receipt_reading(receipt[1], moment=now)
            if reading.known:
                by_account[name].append(Candidate(source="receipt", reading=reading))
        stream = budget._newest_stream_reading(
            runs_by_account.get(name, ()), moment=now
        )
        if stream is not None:
            by_account[name].append(Candidate(source="stream", reading=stream))

    # A promoted or unrelated Codex run may have no live crew pointer at all.
    # Its client rollout still records the account's rate limits, so scan the
    # durable rollout homes and let the newest event for each account speak.
    session_backends = {
        str(row.get("session_id")): budget._run_backend(row)
        for row in [*rows, *live]
        if isinstance(row, Mapping) and row.get("session_id")
    }
    isolated_home = os.environ.get(RECKON_HOME_ENV)
    sessions_root = (
        Path(isolated_home) / "codex-home" / "sessions"
        if isolated_home
        else rollout_module.CLIENT_SESSIONS_DIR
    )
    rollout_candidates = _codex_rollout_candidates(
        wanted,
        root=rollout_root or sessions_root,
        runs_root=crew_runs.runs_dir(),
        moment=now,
        session_backends=session_backends,
        live_run_ids={str(row.get("run_id")) for row in live if row.get("run_id")},
        wallets=_wallet_map(wanted, _resolved_config(project, root)),
    )
    for account, candidate in rollout_candidates.items():
        by_account.setdefault(account, []).append(candidate)

    # A session's rollout receipt carries no stamp of its own, so a figure taken
    # from one cannot be dated by the instant the provider reported it — only by
    # the run record that named the session, a stamp that is always at least as
    # late as the report.  Such a figure stands only where no rollout file
    # reached the account, and only for a caller that supplied the reader: the
    # production gather scans every rollout home above and dates each candidate
    # by its own event, so a later stamp on the record can never make an older
    # figure the newest.
    if rollouts is not None:
        for name in sorted(wanted):
            if name in rollout_candidates:
                continue
            session = sessions.get(name)
            if session is None:
                continue
            reading = budget._rollout_reading(
                budget._read_rollout(session[1], rollouts),
                observed_at=session[2],
                moment=now,
            )
            if reading.known:
                by_account[name].append(Candidate(source="rollout", reading=reading))
    return by_account


ROLLOUT_TAIL_BYTES = 1_048_576
ROLLOUT_MAX_AGE_SECONDS = 24 * 3600


def _resolved_config(project: str | None, root: str | Path | None) -> Mapping[str, Any]:
    """The flight config the accounts are declared in, or ``{}``.

    The declaration joining a profile to its account's wallet rides the
    resolved config, so the reader that groups accounts reads the same layers
    its caller resolved. A config that cannot be read declares no wallet, which
    leaves every account its own rather than inventing a grouping.
    """
    from reckon import flight

    try:
        return flight.resolve(project, checkout_path=root).config
    except (flight.FlightConfigError, OSError, ValueError):
        return {}


def _wallet_map(
    accounts: Iterable[str], config: Mapping[str, Any] | None
) -> dict[str, str | None]:
    """Each account's wallet: the quota its name draws on, or ``None``.

    Two names share one wallet when the resolved flight config declares them in
    one ``budget_group`` — the account quota they draw on — or, failing that,
    when the model catalogue resolves them to one lane, which is how a profile
    name and its aliases reach a lane the config carries no entry for. The
    join is that declaration, never a name prefix: a backend whose name merely
    begins with another account's name draws on no wallet, so it is never
    published a position that was measured for an account it does not use.
    """
    from reckon import ledger
    from reckon.crew import budget_group

    wallets: dict[str, str | None] = {}
    for raw in accounts:
        backend = str(raw)
        group = budget_group.declared_group_for(config, backend)
        if group:
            wallets[backend] = f"group:{group}"
            continue
        try:
            lane, _key = ledger.resolve_name(backend)
        except ValueError:
            lane = None
        wallets[backend] = f"lane:{lane}" if lane else None
    return wallets


@dataclass(frozen=True)
class RolloutEvent:
    """One rollout file's newest rate-limit reading, dated by its own event.

    A client interleaves a ``session_meta`` record naming its session with the
    provider's ``rate_limits`` objects, and each such object carries the record's
    own timestamp.  The reading is the newest of those objects, and the stamp is
    the instant the provider reported it rather than any later stamp on the run
    record that named the session.
    """

    session_id: str
    observed_at: datetime
    rate_limits: Mapping[str, Any]


def _read_rollout_event(path: Path) -> RolloutEvent | None:
    """The newest ``rate_limits`` event in one rollout file, with its own stamp.

    The session id is taken from the file's ``session_meta`` record, because that
    is where the file names the run it belongs to.  A file with no dated
    rate-limit event resolves nothing rather than borrowing a stamp from
    elsewhere.
    """
    from reckon import budget

    latest: tuple[datetime, Mapping[str, Any]] | None = None
    session_id = ""
    try:
        with path.open("rb", buffering=0) as stream:
            first = stream.readline()
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - ROLLOUT_TAIL_BYTES))
            tail = stream.read().decode("utf-8", errors="ignore")
        lines = [first.decode("utf-8", errors="ignore"), *tail.splitlines()]
        for line in lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, Mapping):
                continue
            payload = record.get("payload")
            if record.get("type") == "session_meta" and isinstance(payload, Mapping):
                session_id = str(payload.get("session_id") or payload.get("id") or "")
            if not isinstance(payload, Mapping):
                continue
            limits = payload.get("rate_limits")
            stamp = budget._parse_stamp(record.get("timestamp"))
            if (
                isinstance(limits, Mapping)
                and stamp is not None
                and (latest is None or stamp > latest[0])
            ):
                latest = (stamp, limits)
    except (OSError, UnicodeError):
        return None
    if latest is None:
        return None
    observed, limits = latest
    return RolloutEvent(session_id=session_id, observed_at=observed, rate_limits=limits)


def _session_rollout_paths(session_id: str, run_id: str | None) -> list[Path]:
    """Every rollout file one session may occupy, across the homes it can hold.

    A live run's rollout is written under its own harness home, while a session
    the operator drove directly lives in the client sessions home, so both are
    searched and the newest event across them wins.
    """
    from reckon.crew import rollout as rollout_module

    pattern = f"*/*/*/rollout-*-{session_id}.jsonl"
    isolated = os.environ.get(RECKON_HOME_ENV)
    sessions_root = (
        Path(isolated) / "codex-home" / "sessions"
        if isolated
        else rollout_module.CLIENT_SESSIONS_DIR
    )
    paths = list(sessions_root.glob(pattern)) if sessions_root.is_dir() else []
    if run_id:
        paths.extend(rollout_module.run_home_rollout_paths(session_id, run_id=run_id))
    return paths


def read_session_rollout_event(
    session_id: str, *, run_id: str | None = None
) -> RolloutEvent | None:
    """The newest event-dated rate-limit reading for one session's rollout.

    This is the one reader of rollout files: the account scan and the pace path
    both resolve a rollout figure through it, so neither dates a figure by any
    stamp but the event's own.  The newest dated event across the session's files
    is returned, or ``None`` when the session has no rollout carrying one.
    """
    newest: RolloutEvent | None = None
    for path in _session_rollout_paths(session_id, run_id):
        event = _read_rollout_event(path)
        if event is None:
            continue
        if newest is None or event.observed_at > newest.observed_at:
            newest = event
    return newest


def _codex_rollout_candidates(
    accounts: set[str],
    *,
    root: str | Path,
    runs_root: str | Path,
    moment: datetime,
    session_backends: Mapping[str, str],
    live_run_ids: set[str],
    wallets: Mapping[str, str | None],
) -> dict[str, Candidate]:
    """Read recent Codex rollouts from the main home and per-run harness homes."""
    from reckon import budget
    from reckon.crew import rollout as rollout_module

    newest: dict[str, tuple[datetime, Candidate]] = {}
    base = Path(root).expanduser()
    run_base = Path(runs_root).expanduser()
    paths = list(base.glob("*/*/*/rollout-*.jsonl")) if base.is_dir() else []
    if run_base.is_dir():
        cutoff = (moment - timedelta(seconds=ROLLOUT_MAX_AGE_SECONDS)).strftime(
            "%Y%m%d"
        )
        for run in run_base.iterdir():
            if not run.is_dir():
                continue
            run_date = run.name[2:10] if run.name.startswith("r-") else ""
            if (
                run_date.isdigit()
                and run_date < cutoff
                and run.name not in live_run_ids
            ):
                continue
            paths.extend(
                rollout_module.run_home_sessions_root(run).glob("*/*/*/rollout-*.jsonl")
            )
    for path in paths:
        try:
            age = (
                moment - datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
            ).total_seconds()
            if age > ROLLOUT_MAX_AGE_SECONDS:
                continue
        except OSError:
            continue
        event = _read_rollout_event(path)
        if event is None:
            continue
        observed = event.observed_at
        limits = event.rate_limits
        session_id = event.session_id
        account = str(limits.get("limit_id") or "").strip()
        profile = session_backends.get(session_id, "")
        # Configured profiles share the provider's account window when the
        # declaration puts them in one wallet: one declared budget group, or one
        # lane and its aliases. The account a rollout names is always its own
        # member, so a profile the config declares but no wallet claims speaks
        # only for itself rather than for every name that resembles it.
        wallet = wallets.get(account)
        matching = {
            name
            for name in accounts
            if wallet is not None and wallets.get(name) == wallet
        }
        if account in accounts:
            matching.add(account)
        # A rollout names the session it belongs to, so the run's own backend
        # is always a member: it drew the reading itself, whatever name it
        # carries. This is the run's identity, not a resemblance to it.
        if profile in accounts:
            matching.add(profile)
        matching &= accounts
        if not matching:
            continue
        if (
            observed > moment
            or (moment - observed).total_seconds() > ROLLOUT_MAX_AGE_SECONDS
        ):
            continue
        reading = budget._rate_limits_reading(
            limits, observed_at=observed, moment=moment
        )
        if not reading.known:
            continue
        candidate = Candidate(source="rollout", reading=reading)
        for name in matching:
            if name not in newest or observed > newest[name][0]:
                newest[name] = (observed, candidate)
    return {account: candidate for account, (_stamp, candidate) in newest.items()}


def checkout_root() -> Path:
    """The checkout the running module is imported from.

    Derived from this file's own location rather than the interpreter's, so a
    unit installed from a worktree still names the tree whose code it will run.
    """
    return Path(__file__).resolve().parents[2]


def render_service_unit(
    executable: str | Path | None = None,
    *,
    root: str | Path | None = None,
    environment: Mapping[str, str] | None = None,
) -> str:
    """Render the oneshot service that publishes the document one time.

    ``ExecStart`` is the interpreter that ran the install with ``-m
    reckon.crew.paid_lanes --once``, so the timer runs the checkout's own code
    under the environment the command was invoked from. ``WorkingDirectory`` is
    the checkout root, which puts that tree on the module search path even
    where the package is not installed into the interpreter's environment.

    The account probes launch the backend's own tool by name, and a unit the
    manager starts inherits none of the installing shell's environment, so the
    invoking user's ``PATH`` is forwarded as the watch services forward theirs.
    Without it a probe cannot start the tool it reads the account through and
    reports the account unknown.
    """
    interpreter = str(executable or sys.executable)
    working_directory = str(root or checkout_root())
    argv = [interpreter, "-m", "reckon.crew.paid_lanes", "--once"]
    forwarded = dict(environment or {})
    forwarded.setdefault(PATH_ENV, os.environ.get(PATH_ENV) or os.defpath)
    home = os.environ.get(RECKON_HOME_ENV)
    if home:
        forwarded.setdefault(RECKON_HOME_ENV, str(Path(home).expanduser().resolve()))
    return service.render_periodic_service_unit(
        description="publish the metered-backend headroom document",
        exec_start=" ".join(shlex.quote(part) for part in argv),
        working_directory=working_directory,
        environment=forwarded,
        after=SERVICE_AFTER,
    )


def render_timer_unit(*, service_name: str = SERVICE_NAME) -> str:
    """Render the timer that activates the publish service on its own clock."""
    return service.render_periodic_timer_unit(
        description="republish the metered-backend headroom document every five minutes",
        service=service_name,
        interval=REFRESH_INTERVAL,
        boot_delay=BOOT_DELAY,
    )


def install_timer(
    executable: str | Path | None = None,
    *,
    directory: str | Path | None = None,
    run: Callable[[Sequence[str]], Any] | None = None,
) -> dict[str, Any]:
    """Install the refresh service and timer, then bring the timer up.

    The write, reload and enable steps belong to
    :func:`reckon.service.install_timer_units`, the one owner of them, so this
    pass supplies its two rendered units and its unit names and nothing else.
    """
    return service.install_timer_units(
        SERVICE_NAME,
        render_service_unit(executable),
        TIMER_NAME,
        render_timer_unit(),
        directory=Path(directory) if directory is not None else None,
        run=run,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Compose and publish the document; ``--once`` writes it a single time.

    ``--help`` and ``-h`` print the usage and return without composing or
    writing anything, because asking what the command does must not be the same
    act as running it. ``argv`` defaults to the process's own command line, so
    invoking the module as ``python -m reckon.crew.paid_lanes --once --path
    <file>`` publishes where it was asked to rather than to the default
    location; a caller passing a list supplies the same tokens it would have
    typed.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    path: str | None = None
    project: str | None = None
    root: str | None = None
    help_requested = False
    install_requested = False
    index = 0
    while index < len(args):
        flag = args[index]
        if flag in ("--path", "--project", "--checkout-path"):
            index += 1
            value = args[index] if index < len(args) else None
            if flag == "--path":
                path = value
            elif flag == "--project":
                project = value
            else:
                root = value
        elif flag in ("--help", "-h"):
            help_requested = True
        elif flag == "--install-timer":
            install_requested = True
        elif flag == "--once":
            pass
        else:
            path = flag
        index += 1

    if help_requested:
        sys.stdout.write(USAGE)
        return 0

    if install_requested:
        from reckon import service

        try:
            result = install_timer()
        except service.ServiceError as exc:
            print(f"could not install the refresh timer: {exc}")
            return 1
        if result["changed"]:
            print(f"installed {result['timer']}")
        else:
            print(f"{result['timer']} is already current")
        return 0

    from reckon import flight

    try:
        config = flight.resolve(project, checkout_path=root).config
    except flight.FlightConfigError as exc:
        print(f"no flight config to read accounts from: {exc}")
        return 1
    accounts = sorted(str(name) for name in (config.get("backends") or {}))
    moment = datetime.now(tz=UTC)
    sources = (
        gather_sources(accounts, project=project, root=root, moment=moment)
        if accounts
        else {}
    )
    document = publish_document(config, sources, path=path, moment=moment)
    written = document_path(path)
    print(f"wrote {written}: {len(document['accounts'])} account(s)")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
