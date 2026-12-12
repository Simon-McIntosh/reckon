"""Publish and read one session's obligations snapshot.

A coordinator's prompt hook must answer inside a session's first turn and must
not import the plan, backend or ledger derivation modules, so the derivation
moves to the producer: the watch producer recomputes every registered session's
:func:`reckon.crew.obligations.obligations` payload and writes it to
``<config-home>/crew/obligations/<project>/<session>.json`` by writing a
temporary file and renaming it over the old one, so a reader never sees a
partial file. The derivation is imported inside the writer and never at module
level, so importing this module loads no derivation module and costs one stat
on a turn's opening.

Ages are stored as the UTC instant they are measured from rather than a count
of seconds, so a reader computes an age as now minus that instant and a
snapshot never shows a frozen age.

A snapshot is ``fresh`` when all three hold: a process with the recorded pid is
alive and carries the recorded start time (so a reused pid does not pass), its
code stamp equals the stamp computed for the source a restarted producer would
run, and ``computed_at`` is within :data:`FRESHNESS_WINDOW_SECONDS`. Otherwise
it reads as one of five fixed words: ``no-producer`` when no snapshot was
published or its producer is not running, ``no-follower`` when this session has
no snapshot at all while the project's seat names a live producer on another
host, ``producer-stale-code`` when the producer runs source other than what a
restarted one would run, ``follower-released`` when a session whose own follower
has stopped keeps an aged snapshot stamped with older code, and
``stale-snapshot`` when the snapshot is older than the window.

A not-fresh snapshot whose producer is plausibly mid-reload is a fourth
reading, outside :func:`freshness`'s fixed words: :func:`reload_in_progress`
answers it from the shared reload window, so a reader can show the last
snapshot instead of the remedy a genuinely absent producer earns.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sys
import traceback
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# The prompt hook reads a snapshot on every turn's opening, so the window that
# keeps a live producer's snapshot trusted is short enough to notice a stalled
# producer and long enough to survive one skipped sweep.
FRESHNESS_WINDOW_SECONDS = 120.0

# The producer republishes on a floor cadence with no other event, so duties
# that become due by the passage of time appear without a pointer or file move.
FLOOR_TICK_SECONDS = 60.0

FRESH = "fresh"
NO_PRODUCER = "no-producer"
NO_FOLLOWER = "no-follower"
STALE_CODE = "producer-stale-code"
STALE_SNAPSHOT = "stale-snapshot"
FOLLOWER_RELEASED = "follower-released"

STAT_IDENTITY_INTERVAL_SECONDS = 10.0

# A producer re-executes in place when the source stamp it runs moves. Two
# bounds make a healthy reload slow: the throwaway import proof the reloader
# runs before the exec, and the producer's idle poll interval cap, the longest
# it may sleep between noticing the stamp and acting on it. A window exceeding
# both plus a scheduling margin is what a stale code stamp and a silent
# producer are read against: inside it the seat reads as reloading, outside it
# the seat is a producer to cycle or none at all. The prompt hook and the
# follower in ``reckon.cli`` obtain the window from here -- the hook by loading
# this file directly, the follower importing it -- so the two agree on when a
# producer is stale. The cap is mirrored from
# ``reckon.crew.recovery.IDLE_POLL_INTERVAL_CAP_SECONDS`` because that module
# is imported lazily; a test asserts the two figures agree so this cannot drift.
FOLLOWER_RELOAD_PROBE_TIMEOUT_SECONDS = 30.0
PRODUCER_POLL_INTERVAL_CAP_SECONDS = 30.0
PRODUCER_RELOAD_WINDOW_MARGIN_SECONDS = 5.0
PRODUCER_RELOAD_WINDOW_SECONDS = (
    FOLLOWER_RELOAD_PROBE_TIMEOUT_SECONDS
    + PRODUCER_POLL_INTERVAL_CAP_SECONDS
    + PRODUCER_RELOAD_WINDOW_MARGIN_SECONDS
)

# A state directory's ``runs`` subtree changes on every run event, and those
# changes reach the producer as pointer transitions, so the sweep does not walk
# it.
_RUNS_DIRNAME = "runs"

# The keys this module adds to the derived payload, and the ones it removes
# from a stored snapshot on the way back to the payload's shape. The findings
# are one such key: they record what the sweep could not read, which is a fact
# about the reading rather than a duty the derivation returns.
_AGE_SECONDS = "age_seconds"
_AGE_SINCE = "age_since"
_OLDEST_AGE_SECONDS = "oldest_age_seconds"
_OLDEST_AGE_SINCE = "oldest_age_since"
_FINDINGS = "findings"
_SNAPSHOT_KEYS = ("computed_at", "stream_offset", "producer", _FINDINGS)

# A finding is rendered into the duty list under its own kind, so the checklist
# a reader formats names every path the sweep could not read beside the duties
# it did derive. The kind is a reading rather than a duty of the derivation:
# the sweep records it, and the reader reconstructs the row from the stored
# findings rather than trusting an echo.
_UNREADABLE_RECORD_KIND = "unreadable-review-record"

# A review record the reader cannot use is one of two faults, and the duty
# names which so the reader acts rather than waiting. A record met mid-write
# does not parse, and its remedy is to read it again or drop the unfinished
# file. A record that parses but holds findings stating no claim is complete
# and will never change however long a writer is waited on, so its remedy
# rewrites the record or resumes the reviewing run. The reader reports the
# second fault as this message, and the count it carries is how many entries it
# found claimless.
_CLAIMLESS_RECORD_ERROR = re.compile(
    r"(?P<count>\d+) finding\(s\) in this record state no claim"
)

# The fields a stored finding may state its claim under, in the order the
# review reader reads them. Mirrored from
# ``reckon.crew.review.FINDING_CLAIM_FIELDS`` because that module is imported
# lazily and a snapshot is rendered on a prompt hook's path; a test asserts the
# two agree so this cannot drift.
FINDING_CLAIM_FIELDS: tuple[str, ...] = ("text", "summary", "detail", "title")


def _config_home() -> Path:
    """Resolve the config home the way the rest of the tool resolves it.

    Repeated here rather than imported: importing the store pulls the package
    that carries every derivation with it, which is the cost this module exists
    to avoid on a prompt hook's path.
    """
    env = os.environ.get("RECKON_HOME")
    if env:
        return Path(env).expanduser().resolve()
    xdg = Path.home() / ".config" / "reckon"
    if xdg.exists():
        return xdg
    return Path.home() / "docs-server"


def crew_home() -> Path:
    """Directory holding the fleet's transient state — runs, watch, snapshots."""
    return _config_home() / "crew"


def obligations_home() -> Path:
    """Directory holding every project's published session snapshots."""
    return crew_home() / "obligations"


def live_pointer_path(run_id: str) -> Path:
    """Path of one run's live pointer.

    Repeated here rather than read through ``runs`` for the reason this module
    repeats the config home: the prompt hook resolves a held answer without
    importing the crew package.
    """
    return crew_home() / "live" / f"{run_id}.json"


def _deferral_files() -> list[Path]:
    """Every file that could hold one deferral, promoted records first."""
    paths: list[Path] = []
    for directory in (crew_home() / "acknowledgements", crew_home() / "live"):
        try:
            paths.extend(sorted(directory.glob("*.json")))
        except OSError:
            continue
    return paths


def _read_deferral(path: Path) -> dict[str, Any]:
    """One deferral record from a file, or an empty mapping."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _carried_deferral(record: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The deferral a live pointer or a promoted record carries, or None.

    A live run keeps its deferral beside its closure disposition, under the
    ``acknowledgement`` field; a run already promoted has no pointer, so the
    deferral is a file of its own whose top level *is* the deferral, carrying
    ``reason`` and ``until`` with the run and project it names.
    """
    recorded = record.get("acknowledgement")
    if isinstance(recorded, Mapping):
        return recorded
    if record.get("until") or record.get("until_condition"):
        return record
    return None


def deferrals_recorded(project: str) -> bool:
    """Whether any run of this project carries a recorded deferral.

    Applying a deferral can only change a list when one is recorded, and
    reading the records and their conditions costs the crew facade -- every
    derivation module with it -- which the prompt path must not load. A
    deferral lives on a live run's pointer and, once the run is promoted, in
    one file under the record's own directory; both paths are repeated here for
    the reason this module repeats the config home.
    """
    for path in _deferral_files():
        record = _read_deferral(path)
        if not record or _carried_deferral(record) is None:
            continue
        if str(record.get("project") or project) != project:
            continue
        return True
    return False


def cleanup_intent_path(run_id: str) -> Path:
    """Path of the release the terminal cleanup queue holds for one run.

    Written before a run's pointer is retired and retired only once the release
    is done, so its presence means the run's workspace has an owner with work
    already scheduled for it.

    Repeated here rather than read through ``terminal_cleanup.cleanup_path`` for
    the reason this module repeats the config home: the prompt hook resolves a
    held answer by loading this file alone, so importing that module would drag
    the crew package into the hook's interpreter.
    """
    return crew_home() / "cleanup" / f"{run_id}.json"


def _token(name: str, fallback: str) -> str:
    """The filesystem-safe stem ``runs`` gives a project or session name."""
    return re.sub(r"[^A-Za-z0-9._-]", "-", name).strip("-") or fallback


def _lock_stem(name: str, fallback: str) -> str:
    """The ``<readable>-<digest>`` stem a name's advisory-lock path carries."""
    return f"{_token(name, fallback)}-{hashlib.sha256(name.encode()).hexdigest()[:12]}"


def follower_dir(project: str) -> Path:
    """Directory holding one delivery registration per session of a project.

    Repeated here rather than read through ``runs`` for the same reason the
    config home is: the prompt hook must resolve the session without importing
    the crew package, whose facade loads every derivation module.
    """
    return crew_home() / "watch" / f"{_lock_stem(project, 'project')}.followers"


def follower_lock_path(project: str, session: str) -> Path:
    """Advisory-lock path naming one session's delivery registration."""
    return follower_dir(project) / f"{_lock_stem(session, 'session')}.lock"


def read_followers(project: str) -> list[dict[str, Any]]:
    """Read every registration in one project's watch directory, as stored.

    Each row carries the session name (the record's own, falling back to the
    file's stem) and the stored record itself, so a reader resolves a session
    exactly as ``runs.list_followers`` would without loading the crew package.
    An unreadable or malformed registration resolves to no row rather than
    raising into a hook.
    """
    directory = follower_dir(project)
    if not directory.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.lock")):
        try:
            record = json.loads(path.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            record = {}
        if not isinstance(record, dict):
            record = {}
        rows.append(
            {"session": str(record.get("session") or path.stem), "follower": record}
        )
    return rows


def _project_token(project: str) -> str:
    """A filesystem-safe rendering of a project name."""
    return re.sub(r"[^A-Za-z0-9._-]", "-", project).strip("-") or "project"


def _session_token(session: str) -> str:
    """A filesystem-safe, collision-free rendering of a session name.

    A session name is arbitrary text, so a name that is not already a safe
    path component is shortened to a readable stem plus a digest of the whole
    name: two names that sanitise alike must not share one snapshot.
    """
    readable = re.sub(r"[^A-Za-z0-9._-]", "-", session).strip("-") or "session"
    if readable == session:
        return readable
    digest = hashlib.sha256(session.encode()).hexdigest()[:12]
    return f"{readable}-{digest}"


def snapshot_dir(project: str) -> Path:
    """Directory holding one project's published session snapshots."""
    return obligations_home() / _project_token(project)


def snapshot_path(project: str, session: str) -> Path:
    """Path of one session's published snapshot."""
    return snapshot_dir(project) / f"{_session_token(session)}.json"


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _iso(instant: datetime) -> str:
    return instant.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_instant(value: Any) -> datetime | None:
    """Read one stored instant through the repository's shared UTC parser.

    The shared parser keeps this module's own policy: a value carrying no zone
    is read as UTC, which is what every stamp written here states and the only
    reading that does not depend on the machine that happens to run the code.
    It is imported where it is used rather than at module level because the
    prompt hook loads this file by path, so the package it lives in is not
    guaranteed to be importable while this module's body runs.
    """
    from reckon._timestamps import parse_utc

    return parse_utc(value)


# ── Reader ──────────────────────────────────────────────────────────────────


def read_snapshot(project: str, session: str) -> dict[str, Any] | None:
    """Read one session's snapshot: one stat and one small JSON read.

    An absent or unreadable file is None rather than an error: a session whose
    producer has never published has no snapshot, and the hook that reads this
    speaks a line naming the remedy instead of raising into the session.
    """
    try:
        text = snapshot_path(project, session).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        document = json.loads(text)
    except ValueError:
        return None
    return document if isinstance(document, dict) else None


# ── Station reader ──────────────────────────────────────────────────────────


def station_runtime_candidate(
    *,
    environ: Mapping[str, str] | None = None,
    run_user_root: str | Path | None = None,
) -> tuple[Path | None, str]:
    """The node's station root and which candidate produced it.

    Resolved by :func:`reckon.node_runtime.runtime_root_candidate`, which the
    station's store and the dispatch that asks a session host read too. It is
    stated outside the crew package because the prompt hook loads this module
    by file path and cannot reach ``reckon.crew``.
    """
    from reckon import node_runtime

    return node_runtime.runtime_root_candidate(
        environ=environ, run_user_root=run_user_root
    )


STATION_SNAPSHOT_NAME = "station-snapshot.json"
STATION_HEARTBEAT_NAME = "station-heartbeat.json"


def station_database_name() -> str:
    """The store's own file name, read from the one definition of it."""
    from reckon import node_runtime

    return node_runtime.STATION_DATABASE_NAME


# A heartbeat older than this is reported stale rather than trusted: the
# station beats from a thread of its own for as long as its process lives, so
# this is a station that stopped.
STATION_STALE_SECONDS = FRESHNESS_WINDOW_SECONDS

# Beside its heartbeat the station keeps the stage a tick has entered and the
# instants that bound that tick. The beat answers whether the process is alive
# and these answer whether it is making progress, and the two are different
# questions: a tick that spends minutes in one per-project refresh leaves a
# fresh beat beside a tick that has run past the window. The writer names both
# the keys and the stages through here, so the two readings cannot drift.
STATION_TICK_STAGE_KEY = "tick_stage"
STATION_TICK_STARTED_AT_KEY = "tick_started_at"
STATION_TICK_FINISHED_AT_KEY = "tick_finished_at"
STATION_LAST_TICK_KEY = "last_tick"
# What a stage that outlives its bound reports: the project whose work it is in
# and the read it has not finished. A stage name and an age alone say the
# station is slow without saying whose work or which read, so a stale station
# could only be diagnosed after the tick returned.
STATION_TICK_PROGRESS_KEY = "tick_progress"
# The last finished sweep pass, carrying what it recomputed beside the tick's
# own counts. It is a station key like ``last_tick`` so a reader off the node
# answers both passes from the one published reading rather than reaching the
# sweep's per-project files.
STATION_LAST_SWEEP_KEY = "last_sweep"
STATION_TICK_STAGES = (
    "store-tick",
    "classify",
    "heartbeat",
    "per-project-refresh",
    "publish",
)

# The three readings one station answer carries. ``stopped`` is a beat past the
# window, ``slow`` a fresh beat with one tick running past it, and ``live``
# everything else, including the beat between two ticks.
STATION_LIVE = "live"
STATION_SLOW = "slow"
STATION_STOPPED = "stopped"


def station_snapshot_path(project: str, *, home: str | Path | None = None) -> Path:
    """Where a station republishes one project's snapshot for off-node readers."""
    base = Path(home) if home is not None else crew_home()
    return base / "obligations" / _project_token(project) / STATION_SNAPSHOT_NAME


def station_reading_path(
    host: str, job: str, *, home: str | Path | None = None
) -> Path:
    """One small health publication per station host and allocation."""
    base = Path(home) if home is not None else crew_home()
    identity = hashlib.sha256(json.dumps([host, job]).encode()).hexdigest()
    return base / "station-readings" / f"{identity}.json"


def publish_station_reading(
    markers: Mapping[str, str], *, home: str | Path | None = None
) -> Path:
    """Publish the beat and tick without rewriting any session's obligations."""
    from reckon._store import write_json_atomically

    host, job = socket.gethostname(), os.environ.get("SLURM_JOB_ID", "")
    return write_json_atomically(
        station_reading_path(host, job, home=home),
        {"host": host, "job": job, "station": dict(markers)},
        fsync=False,
    )


def _exported_station_markers(
    station: Mapping[str, Any], *, home: str | Path | None = None
) -> dict[str, Any]:
    """Use health from the exporting station only, never an unrelated live one."""
    markers = dict(station)
    host, job = station.get("host"), station.get("job")
    if not isinstance(host, str) or not host or not isinstance(job, str):
        return markers
    try:
        reading = json.loads(station_reading_path(host, job, home=home).read_text())
    except (OSError, ValueError):
        return markers
    if not isinstance(reading, Mapping) or (
        reading.get("host"),
        reading.get("job"),
    ) != (
        host,
        job,
    ):
        return markers
    current = reading.get("station")
    if not isinstance(current, Mapping):
        return markers
    beat = _parse_instant(current.get("heartbeat"))
    carried = _parse_instant(station.get("heartbeat"))
    if beat is not None and (carried is None or beat >= carried):
        return dict(current)
    return markers


def station_heartbeat_age(value: Any, *, now: datetime | None = None) -> int | None:
    """How many seconds ago the station beat, or None when the stamp is unreadable."""
    stamped = _parse_instant(value)
    if stamped is None:
        return None
    instant = _utc_now() if now is None else now
    return max(0, int((instant - stamped).total_seconds()))


def station_tick_reading(
    markers: Mapping[str, Any], *, now: datetime | None = None
) -> tuple[str, int | None]:
    """The stage the station's running tick is in, and how long it has run.

    A tick is running when the start instant it recorded is later than the last
    finish the same station recorded, which is what tells the tick between two
    beats from one that never returned. The stage is returned either way, so a
    reader can name the work a station was last in, and the age only for a tick
    still running: a finished tick's age measures nothing a reader acts on.
    """
    stage = str(markers.get(STATION_TICK_STAGE_KEY) or "")
    started = _parse_instant(markers.get(STATION_TICK_STARTED_AT_KEY))
    if started is None:
        return stage, None
    finished = _parse_instant(markers.get(STATION_TICK_FINISHED_AT_KEY))
    if finished is not None and finished >= started:
        return stage, None
    instant = _utc_now() if now is None else now
    return stage, max(0, int((instant - started).total_seconds()))


def _tick_progress_reading(markers: Mapping[str, Any]) -> dict[str, Any]:
    """The project and read a running stage is inside, once it overruns.

    Present only while an overrun is being reported, so a healthy tick publishes
    no progress record rather than an empty one a reader would take for a stage
    that had nothing to name.
    """
    try:
        record = json.loads(markers.get(STATION_TICK_PROGRESS_KEY) or "null")
    except (TypeError, ValueError):
        return {}
    return {"tick_progress": record} if isinstance(record, dict) else {}


def _last_tick_reading(markers: Mapping[str, Any]) -> dict[str, Any]:
    """The completed measurement, retained while the current tick runs."""
    try:
        record = json.loads(markers.get(STATION_LAST_TICK_KEY) or "null")
    except (TypeError, ValueError):
        return {}
    return {"last_tick": record} if isinstance(record, dict) else {}


def _last_sweep_reading(markers: Mapping[str, Any]) -> dict[str, Any]:
    """The last finished sweep pass, with what it recomputed.

    Present only once a pass has finished, so a station that has ticked but
    never swept reports no sweep reading rather than an empty one a reader
    would take for a pass that did no work.
    """
    try:
        record = json.loads(markers.get(STATION_LAST_SWEEP_KEY) or "null")
    except (TypeError, ValueError):
        return {}
    return {"last_sweep": record} if isinstance(record, dict) else {}


def _running_tick_start(markers: Mapping[str, Any], tick_age: int | None) -> str:
    """The instant the running tick started, and "" when no tick is running.

    A finished tick's start names work already done, so a reader that would
    report one row per tick is handed nothing to key on once the tick ends.
    """
    if tick_age is None:
        return ""
    return str(markers.get(STATION_TICK_STARTED_AT_KEY) or "")


def station_state(*, heartbeat_age: int | None, tick_age: int | None) -> str:
    """The one verdict a beat and a running tick's age make.

    ``stopped`` is decided by the beat alone: a station can be quiet because
    the fleet is quiet, which is not a station that stopped. A fresh beat with
    a tick that has outlived the window is ``slow`` instead -- alive, working,
    and not something to cycle. Two surfaces ask this question about the same
    station, so they ask it here rather than each deciding what "slow" means.
    """
    if heartbeat_age is None or heartbeat_age > STATION_STALE_SECONDS:
        return STATION_STOPPED
    if tick_age is not None and tick_age > STATION_STALE_SECONDS:
        return STATION_SLOW
    return STATION_LIVE


def _station_read(database: Path, read: Callable[[Any], Any]) -> tuple[bool, Any]:
    """Run ``read`` against a station database, read-only first then plainly.

    A read-only handle cannot open a WAL database until its shared-memory file
    exists, so a station that has just started is read through an ordinary
    handle; every statement a caller issues through this is a read either way.
    ``(False, None)`` when neither handle answers, which is a store that
    cannot be read at all rather than one answering with nothing.
    """
    import sqlite3

    for read_only in (True, False):
        try:
            connection = (
                sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=1.0)
                if read_only
                else sqlite3.connect(database, timeout=1.0)
            )
        except sqlite3.Error:
            continue
        try:
            return True, read(connection)
        except sqlite3.Error:
            continue
        finally:
            connection.close()
    return False, None


def _station_markers(connection: Any) -> dict[str, str]:
    """The station's beat and tick, without unrelated maintenance records."""
    markers = {
        str(key): str(value)
        for key, value in connection.execute(
            "SELECT key, value FROM station WHERE key IN (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "heartbeat",
                STATION_TICK_STAGE_KEY,
                STATION_TICK_STARTED_AT_KEY,
                STATION_TICK_FINISHED_AT_KEY,
                "store_identity",
                STATION_LAST_TICK_KEY,
                STATION_LAST_SWEEP_KEY,
                STATION_TICK_PROGRESS_KEY,
            ),
        )
    }
    # The beat is independent of SQLite's writer lock. Bind it to this store
    # so replacing a database cannot borrow the previous store's liveness.
    database = connection.execute("PRAGMA database_list").fetchone()[2]
    try:
        beat = json.loads((Path(database).parent / STATION_HEARTBEAT_NAME).read_text())
    except (OSError, ValueError):
        return markers
    if (
        isinstance(beat, Mapping)
        and markers.get("store_identity")
        and (beat.get("store_identity") == markers["store_identity"])
    ):
        stamped = _parse_instant(beat.get("heartbeat"))
        carried = _parse_instant(markers.get("heartbeat"))
        if stamped is not None and (carried is None or stamped >= carried):
            markers["heartbeat"] = str(beat["heartbeat"])
    return markers


def _read_station_document(
    project: str, session: str, *, environ: Mapping[str, str] | None = None
) -> tuple[dict[str, Any], dict[str, str]] | None:
    """The session's document from the station store, with the station's markers.

    The markers are the station table's own key/value rows -- the heartbeat and
    the tick's stage and bounding instants -- read in the same cursor as the
    document so a reader sees one station's beat beside one station's tick.

    An absent store, a missing row, a row written for another project and an
    unreadable database all answer None: a reader falls through to the exported
    snapshot and then to the producer reading it had before the station existed.
    """
    root, _source = station_runtime_candidate(
        environ=os.environ if environ is None else environ
    )
    if root is None:
        return None
    database = root / station_database_name()
    if not database.is_file():
        return None

    def read(connection: Any) -> tuple[Any, dict[str, str]]:
        row = connection.execute(
            "SELECT payload FROM obligations WHERE session = ?", (session,)
        ).fetchone()
        return row, _station_markers(connection)

    answered, found = _station_read(database, read)
    if not answered:
        return None
    row, markers = found
    if row is None:
        return None
    try:
        wrapper = json.loads(str(row[0]))
    except ValueError:
        return None
    document = wrapper.get("document") if isinstance(wrapper, Mapping) else None
    if (
        not isinstance(document, Mapping)
        or str(document.get("project") or "") != project
    ):
        return None
    return dict(document), markers


def read_station_tick(
    *,
    now: datetime | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """The station store's own beat and running tick, read without a session.

    This is the local station's answer without a session document:
    the beat, the stage a running tick has entered, the instant that tick
    started, and the verdict those two ages make. The started instant identifies
    the tick, so a reader can report one row per tick rather than one per sample.

    None when the store cannot answer at all -- absent, unreadable, or holding
    no beat -- which leaves the caller its previous reading rather than a
    verdict invented from nothing.
    """
    root, _source = station_runtime_candidate(
        environ=os.environ if environ is None else environ
    )
    if root is None:
        return None
    database = root / station_database_name()
    if not database.is_file():
        return None
    answered, markers = _station_read(database, _station_markers)
    if not answered:
        return None
    instant = _utc_now() if now is None else now
    age = station_heartbeat_age(markers.get("heartbeat"), now=instant)
    if age is None:
        return None
    stage, tick_age = station_tick_reading(markers, now=instant)
    return {
        "state": station_state(heartbeat_age=age, tick_age=tick_age),
        "heartbeat_age_seconds": age,
        "tick_stage": stage,
        "tick_age_seconds": tick_age,
        "tick_started_at": _running_tick_start(markers, tick_age),
        "stale": age > STATION_STALE_SECONDS,
        **_last_tick_reading(markers),
        **_tick_progress_reading(markers),
        **_last_sweep_reading(markers),
    }


def _read_station_export(
    project: str, session: str, *, home: str | Path | None = None
) -> dict[str, Any] | None:
    """The session's document from the snapshot a station exported, or None."""
    try:
        text = station_snapshot_path(project, home=home).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        snapshot = json.loads(text)
    except ValueError:
        return None
    if not isinstance(snapshot, Mapping):
        return None
    sessions = snapshot.get("sessions")
    if not isinstance(sessions, Mapping):
        return None
    document = sessions.get(session)
    if not isinstance(document, Mapping):
        return None
    exported = dict(document)
    exported.setdefault("project", snapshot.get("project"))
    station = snapshot.get("station")
    exported["_station_markers"] = (
        _exported_station_markers(station, home=home)
        if isinstance(station, Mapping)
        else {}
    )
    return exported


def station_sessions(project: str) -> set[str]:
    """Session identities published for a project, locally or in its export."""
    sessions: set[str] = set()
    root, _source = station_runtime_candidate(environ=os.environ)
    if root is not None:
        database = root / station_database_name()
        if database.is_file():
            answered, rows = _station_read(
                database,
                lambda connection: connection.execute(
                    "SELECT session, payload FROM obligations"
                ).fetchall(),
            )
            if answered:
                for session, raw in rows:
                    try:
                        wrapper = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    document = (
                        wrapper.get("document")
                        if isinstance(wrapper, Mapping)
                        else None
                    )
                    if (
                        isinstance(document, Mapping)
                        and document.get("project") == project
                    ):
                        sessions.add(str(session))
    try:
        exported = json.loads(
            station_snapshot_path(project).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        exported = None
    if isinstance(exported, Mapping) and exported.get("project") == project:
        documents = exported.get("sessions")
        if isinstance(documents, Mapping):
            sessions.update(str(session) for session in documents)
    return sessions - {""}


def read_station_answer(
    project: str,
    session: str,
    *,
    now: datetime | None = None,
    environ: Mapping[str, str] | None = None,
    home: str | Path | None = None,
) -> dict[str, Any] | None:
    """One session's obligations from the station, or None when it cannot answer.

    The station on this node is read first, then the snapshot a station exported
    for readers off its node. The answer carries the payload in the shape the
    derivation returns and the readings of the station itself: the heartbeat's
    age, the tick's current stage and age, the instant a running tick started,
    and the ``state`` those two ages make.

    ``stopped`` is the only state a restart answers, and only the beat decides
    it: a station can be quiet because the fleet is quiet, which is not a
    station that stopped. A fresh beat with a tick that has outlived the window
    is ``slow`` instead -- alive, working, and not something to cycle. An
    exported snapshot uses the exporting station's independent health
    publication when available, so a long derivation does not freeze the beat
    or hide the running tick from a reader on another node.

    ``stale`` describes that heartbeat. ``answer_stale`` separately identifies
    retained duties, whose ``payload.stale`` marking carries their current age:
    an alive station can still be reading a project's replacement answer.
    """
    instant = _utc_now() if now is None else now
    found = _read_station_document(project, session, environ=environ)
    source = "station"
    if found is None:
        exported = _read_station_export(project, session, home=home)
        if exported is None:
            return None
        found = (exported, exported.pop("_station_markers"))
        source = "snapshot"
    document, markers = found
    age = station_heartbeat_age(markers.get("heartbeat"), now=instant)
    stale = age is None or age > STATION_STALE_SECONDS
    stage, tick_age = station_tick_reading(markers, now=instant)
    state = station_state(heartbeat_age=age, tick_age=tick_age)
    payload = live_payload(document, now=instant)
    return {
        "source": source,
        "state": state,
        "payload": payload,
        "heartbeat_age_seconds": age,
        "tick_stage": stage,
        "tick_age_seconds": tick_age,
        "tick_started_at": _running_tick_start(markers, tick_age),
        "stale": stale,
        "answer_stale": isinstance(payload.get("stale"), Mapping),
        **_last_tick_reading(markers),
        **_tick_progress_reading(markers),
    }


# ── Model catalogue notices ─────────────────────────────────────────────────


def model_catalogue_snapshot_path() -> Path:
    """The path the model catalogue publishes its snapshot to.

    Resolved here so the prompt hook reads the notices without importing
    ``reckon.crew.model_catalogue``, whose package the hook must not reach on a
    turn's opening, and so the hook and the catalogue agree on where the
    notices live.
    """
    return crew_home() / "model-catalogue" / "snapshot.json"


def read_model_catalogue_snapshot() -> dict[str, Any]:
    """Read the published model catalogue snapshot, or an empty mapping.

    An absent or unreadable snapshot reads as empty rather than raising: the
    catalogue is refreshed by the watch producer, so a session that has never
    had one simply has no notices.
    """
    try:
        document = json.loads(
            model_catalogue_snapshot_path().read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def unacknowledged_model_notices(
    document: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """The snapshot's notices that no acknowledgement has taken up.

    This is the one definition of "unacknowledged": a notice is unacknowledged
    until it carries an ``acknowledgement``. The hook that counts them and the
    view that lists them both read the notices through here, so the count a
    coordinator sees and the list it opens cannot disagree.
    """
    notices = document.get("notices")
    if not isinstance(notices, list):
        return []
    return [
        dict(item)
        for item in notices
        if isinstance(item, Mapping) and not item.get("acknowledgement")
    ]


def _process_stat_fields(pid: Any) -> list[str]:
    """The space-separated per-process stat fields, or [] when unreadable.

    The comm field is parenthesised and may itself hold spaces and closing
    parentheses, so the split begins after the final ``)``.
    """
    try:
        value = int(pid)
        stat = Path(f"/proc/{value}/stat").read_text(encoding="utf-8")
    except (OSError, TypeError, ValueError):
        return []
    return stat[stat.rfind(")") + 2 :].split()


def process_start_time(pid: Any) -> str | None:
    """The kernel start tick that distinguishes a reused process id, or None."""
    fields = _process_stat_fields(pid)
    return fields[19] if len(fields) > 19 else None


def _process_is_running(pid: Any) -> bool:
    """Whether this host's table currently holds that pid as a live process."""
    fields = _process_stat_fields(pid)
    if not fields:
        return False
    # A zombie answers a zero signal while its process has already exited, and
    # a producer is not running once it is one.
    return fields[0] != "Z"


def _records_the_live_producer(producer: Mapping[str, Any]) -> bool:
    """Whether the recorded pid is alive *and* carries the recorded start time.

    The start time is required rather than optional: it is the whole reason it
    is recorded, so a snapshot naming a pid with no start time, or one whose
    start time is unreadable, is not evidence of a live producer.
    """
    pid = producer.get("pid")
    recorded = str(producer.get("pid_start_time") or "")
    if not recorded or not _process_is_running(pid):
        return False
    return process_start_time(pid) == recorded


def live_foreign_seat_host(project: str | None) -> str:
    """The host a live foreign seat names, or an empty string.

    The watch module owns the judgement of whether a seat names a foreign host
    whose stream is still fresh, so it is asked rather than re-derived here;
    the import is deferred to this call so the reader's module-level surface,
    which the prompt hook loads on a turn's opening, stays free of it. The host
    is returned rather than a flag so a reader can name the node a live
    producer is on, and every caller that needs only the yes/no tests this.
    """
    if not project:
        return ""
    from reckon.crew import watch_unit

    return watch_unit.live_foreign_seat_host(project)


def live_foreign_seat(project: str | None) -> tuple[str, str]:
    """The live foreign seat's host and stamp, taken from the same record."""
    if not project:
        return "", ""
    from reckon.crew import watch_unit

    return watch_unit.live_foreign_seat(project)


# ── Code stamp ──────────────────────────────────────────────────────────────

_PACKAGE_DIR = Path(__file__).resolve().parent.parent

# The CLI's own modules, named relative to the package directory. The
# CLI-owner test reads this declaration to prove no top-level module carrying a
# command is omitted. The stamp itself covers every module under the package,
# so a command module outside this tuple still advances it.
CLI_MODULE_FILES = (
    "cli.py",
    "cli_entry.py",
    "project_setup_commands.py",
    "crew_dispatch_commands.py",
    "crew_follow_commands.py",
    "crew_run_commands.py",
    "project_maintenance_commands.py",
)

# One source file's content digest, kept beside the stat that vouches for it.
# A stamp is re-read at a bounded cadence and most ticks find nothing new, so
# the mtime and size let an untouched file reuse the digest it had last time
# rather than reading every module on every tick. The memo is shared by every
# caller, so one read of a file serves the producer's stamp and a follower's.
_source_digests: dict[str, tuple[int, int, str]] = {}


def _source_content_digest(source: Path, metadata: os.stat_result) -> str:
    """Return a digest of a source file's bytes, reused while its stat holds.

    The stat is a pre-check, not the identity: a tool that rewrites a file with
    identical bytes — a formatter, a checkout restoring the same revision —
    moves the mtime alone, and a stamp keyed on it reloaded every follower for
    nothing. An unchanged mtime and size reuse the last digest; a moved one
    reads the bytes and finds them the same, so the stamp does not move.
    """
    key = str(source)
    cached = _source_digests.get(key)
    if (
        cached is not None
        and cached[0] == metadata.st_mtime_ns
        and cached[1] == metadata.st_size
    ):
        return cached[2]
    try:
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
    except OSError:
        digest = ""
    _source_digests[key] = (metadata.st_mtime_ns, metadata.st_size, digest)
    return digest


def code_stamp(package_dir: Path | None = None) -> str:
    """A stamp that advances when any source a launch can run changes.

    Every ``*.py`` module under the package directory is hashed, not only the
    CLI modules and ``reckon/crew``: the modules a launch is built from —
    ``reckon/_worker_fence.py``, ``reckon/_backends.py``,
    ``reckon/nested_launch.py`` — sit outside those, and a producer that
    reloaded only on a command-module change would keep running stale launch
    code. Keyed on file content rather than mtime and size alone, so a
    rewritten file with identical bytes is not new code.
    """
    root = Path(package_dir) if package_dir is not None else _PACKAGE_DIR
    stamp = hashlib.sha256()
    for source in sorted(root.rglob("*.py")):
        try:
            metadata = source.stat()
        except OSError:
            continue
        stamp.update(str(source.relative_to(root)).encode())
        stamp.update(f":{_source_content_digest(source, metadata)}\n".encode())
    return stamp.hexdigest()


def source_code_stamp(package_dir: Path | None = None) -> str:
    """Read the source identity used by producer records and followers."""
    from reckon import checkout_trust

    package = Path(package_dir) if package_dir is not None else _PACKAGE_DIR
    return checkout_trust.source_code_identity(package)


def _follower_delivering(project: str | None, session: str | None) -> bool:
    """Whether this session's follower registration still delivers.

    The judgement of what counts as a live follower is the publisher's own: it
    republishes only sessions whose registration reads live, so a reader that
    tested a missing lease or the file's age instead would disagree with the
    publisher about one session. A caller naming no session cannot ask the
    question and is answered yes, which keeps every reading it had.

    The import is deferred to this call for the reason the seat read defers its
    own: the prompt hook loads this module by file path on a turn's opening,
    and the crew package a module-scope import would drag in is paid only by a
    read whose snapshot is already past the window.
    """
    if not project or not session:
        return True
    from reckon.crew.follower_registration import _follower_liveness, follower_lock_path

    return bool(_follower_liveness(follower_lock_path(project, session)).get("live"))


def freshness_reading(
    document: Mapping[str, Any] | None,
    *,
    project: str | None = None,
    session: str | None = None,
    current_stamp: str | None = None,
    now: datetime | None = None,
) -> tuple[str, str]:
    """Classify a snapshot and carry the foreign host used for that verdict.

    ``project`` names the seat to consult when no snapshot is held, and when the
    recorded pid is not running on this host. A snapshot published by a producer
    on another node records that node's pid, which this host's process table
    answers for only by accident. A locally absent pid is not by itself an
    absence: the project's seat and host lease cross the shared home and can
    name a live producer elsewhere. The seat's code stamp identifies the
    producer now holding it, even when its predecessor wrote the snapshot.

    The five not-fresh reasons are ``no-producer`` for an absent producer with
    no live seat behind it, ``no-follower`` for no snapshot at all while a live
    producer stands on another host -- the reading a session earns when it has
    no follower of its own with a fresh lease -- ``producer-stale-code`` for a
    producer running source other than the checkout, ``follower-released`` for
    an aged snapshot on older code whose session has no delivering follower of
    its own, and ``stale-snapshot`` for an aged publication on current code.

    ``session`` names whose follower registration is asked about for the
    ``follower-released`` reading. A caller naming none cannot answer that
    question for anyone and gets the code-stamp reading it always had.
    """
    if not isinstance(document, Mapping) or not document:
        host = live_foreign_seat_host(project)
        return (NO_FOLLOWER if host else NO_PRODUCER), host
    producer = document.get("producer")
    producer = producer if isinstance(producer, Mapping) else {}
    # The seat is consulted only when the recorded producer is not live on this
    # host: it crosses the shared home, and reaching for the watch module to
    # read it pulls in the crew facade, which the prompt path must not touch
    # while a live snapshot already answers the reading.
    host = ""
    seat_stamp = ""
    if not _records_the_live_producer(producer):
        host, seat_stamp = live_foreign_seat(project)
        if not host:
            return NO_PRODUCER, host
    stamp = source_code_stamp() if current_stamp is None else current_stamp
    # Older seat records may carry no stamp; retain their snapshot's reading.
    producer_stamp = seat_stamp or str(producer.get("code_stamp") or "")
    computed = _parse_instant(document.get("computed_at"))
    instant = _utc_now() if now is None else now
    aged = (
        computed is not None
        and (instant - computed).total_seconds() > FRESHNESS_WINDOW_SECONDS
    )
    if producer_stamp != stamp:
        # A session whose follower has stopped keeps the snapshot that
        # follower's producer last wrote, so it both stays on the older stamp
        # and ages. This population reads the stale-code word today, and the
        # stale-code remedy names the producer when what the session has to do
        # is arm its own follower. Both conditions are therefore required: an
        # aged snapshot on current code keeps its own reading.
        if aged and not _follower_delivering(project, session):
            return FOLLOWER_RELEASED, host
        return STALE_CODE, host
    if computed is None:
        return STALE_SNAPSHOT, host
    if aged:
        return STALE_SNAPSHOT, host
    return FRESH, host


def freshness(
    document: Mapping[str, Any] | None,
    *,
    project: str | None = None,
    session: str | None = None,
    current_stamp: str | None = None,
    now: datetime | None = None,
) -> str:
    """Return the snapshot's freshness state for callers needing no host."""
    return freshness_reading(
        document, project=project, session=session, current_stamp=current_stamp, now=now
    )[0]


def snapshot_age_seconds(
    document: Mapping[str, Any] | None, *, now: datetime | None = None
) -> int | None:
    """A stored snapshot's age in whole seconds, or None when it has no stamp."""
    if not isinstance(document, Mapping):
        return None
    computed = _parse_instant(document.get("computed_at"))
    if computed is None:
        return None
    instant = _utc_now() if now is None else now
    return max(0, int((instant - computed).total_seconds()))


# ── Reload window ───────────────────────────────────────────────────────────


def producer_reload_window_seconds() -> float:
    """The window a stale or silent producer reads as a reload in progress."""
    return PRODUCER_RELOAD_WINDOW_SECONDS


def watch_reload_state(project: str) -> tuple[str | None, dict[str, Any] | None]:
    """The project's recorded reload intent and deferral from one seat read.

    The seat writes the key as it begins an in-place replacement, and the
    replacement clears it by rewriting the record, so its presence marks a
    reload the seat itself declared. The record is read here as plain JSON
    because the prompt hook resolves it without the crew facade, whose
    ``watch_producer_identity`` reads the same file; an unreadable or
    malformed record resolves to None, exactly as that reader treats it.
    """
    path = crew_home() / "watch" / f"{_lock_stem(project, 'project')}.lock"
    try:
        record = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return None, None
    if not isinstance(record, dict):
        return None, None
    value = record.get("reload_started_at")
    deferred = record.get("reload_deferral")
    return str(value) if value else None, deferred if isinstance(
        deferred, dict
    ) else None


def reload_in_progress(
    document: Mapping[str, Any] | None,
    *,
    state: str,
    reload_started_at: Any = None,
    now: datetime | None = None,
) -> bool:
    """Whether a producer reload reads as in progress rather than an absence.

    Any of three signals means a reload: the snapshot's producer is alive,
    its code stamp is older than the source, and its last publication is within
    the window, so it has not caught up yet; the seat recorded a reload intent
    within the window; or its last publication is within the window although no
    producer is live, which is the gap between the old image exiting and the
    replacement publishing. The code-stamp arm carries the publication bound
    for the same reason the other two do: a producer that stays on older code
    without reloading is one whose replacement is not on its way, so reading it
    as a reload forever would deny it the remedy its not-fresh line carries.
    Outside every signal, a caller answers with that line, and the remedy it
    carries is right because nothing is coming.
    """
    instant = _utc_now() if now is None else now
    window = producer_reload_window_seconds()
    intent = _parse_instant(reload_started_at)
    intent_age = None if intent is None else (instant - intent).total_seconds()
    if intent_age is not None and intent_age <= window:
        return True
    if state not in (STALE_CODE, NO_PRODUCER):
        return False
    age = snapshot_age_seconds(document, now=instant)
    return age is not None and age <= window


# ── Ages ────────────────────────────────────────────────────────────────────


def _age_in_seconds(value: Any, instant: datetime) -> int:
    stamp = _parse_instant(value)
    if stamp is None:
        return 0
    return max(0, int((instant - stamp).total_seconds()))


def _row_measured_from(row: Any, computed_at: datetime) -> Any:
    """One duty row with its age replaced by the instant it is measured from."""
    if not isinstance(row, Mapping):
        return row
    measured = dict(row)
    measured[_AGE_SINCE] = _measured_from(measured.pop(_AGE_SECONDS, 0), computed_at)
    return measured


def _measured_from(seconds: Any, computed_at: datetime) -> str:
    """The instant an age of ``seconds`` was measured from, as a UTC stamp."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        seconds = 0
    return _iso(computed_at - timedelta(seconds=float(seconds)))


def payload_measured_from(payload: Mapping[str, Any], *, computed_at: datetime) -> dict:
    """The derived payload with every age replaced by its measurement instant."""
    document = dict(payload)
    for key in ("obligations", "acknowledged"):
        rows = document.get(key)
        if isinstance(rows, list):
            document[key] = [_row_measured_from(row, computed_at) for row in rows]
    summary = document.get("summary")
    if isinstance(summary, Mapping):
        summary = dict(summary)
        seconds = summary.pop(_OLDEST_AGE_SECONDS, None)
        if seconds is not None:
            summary[_OLDEST_AGE_SINCE] = _measured_from(seconds, computed_at)
        document["summary"] = summary
    return document


def _row_with_age(row: Any, instant: datetime) -> Any:
    """One duty row with its measurement instant turned back into an age.

    The row's time-dependent remedy text is composed again from the refreshed
    age, so a figure printed in prose moves with the clock exactly as the
    numeric age beside it does.
    """
    if not isinstance(row, Mapping):
        return row
    measured = dict(row)
    measured[_AGE_SECONDS] = _age_in_seconds(measured.pop(_AGE_SINCE, None), instant)
    return refresh_overdue_remedy(measured, now=instant)


def _age_of_instant(value: Any, *, now: datetime) -> int:
    """The non-negative age in seconds of one stored instant."""
    stamp = _parse_instant(value)
    if stamp is None:
        return 0
    return max(0, int((now - stamp).total_seconds()))


def _overdue_figure(seconds: int) -> str:
    """How an overdue interval is printed in a duty's remedy text."""
    digits = max(0, int(seconds))
    return f"{digits // 60}m {digits % 60}s"


def _render_overdue_remedy(
    remedy: Mapping[str, Any], *, age: int, now: datetime
) -> str:
    """Compose an overdue duty's text from its intervals at one clock reading."""
    figure = _overdue_figure(int(age))
    stage = str(remedy.get("stage") or "")
    if stage:
        stage_age = _age_of_instant(remedy.get("stage_measured_from"), now=now)
        text = (
            f"review overdue by {figure}: the station's tick has run "
            f"{_overdue_figure(stage_age)} in its {stage} stage, which holds "
            "the reflex's sweep"
        )
        dispatch = str(remedy.get("dispatch") or "")
        if dispatch:
            return f"{text}; dispatch the review now with: {dispatch}"
        return f"{text}; dispatch the review for session {remedy.get('session')!r} now"
    return (
        f"review overdue by {figure}: session {remedy.get('session')!r} "
        "has an armed follower, but its reflex has not dispatched this "
        "run's review; inspect the follower's review pass"
    )


def refresh_overdue_remedy(row: Mapping[str, Any], *, now: datetime) -> dict[str, Any]:
    """One duty row whose time-dependent remedy text is composed at ``now``."""
    refreshed = dict(row)
    remedy = refreshed.get("overdue_remedy")
    age = refreshed.get("age_seconds")
    if not isinstance(remedy, Mapping) or isinstance(age, bool):
        return refreshed
    if not isinstance(age, int):
        return refreshed
    refreshed["next_command"] = _render_overdue_remedy(remedy, age=age, now=now)
    return refreshed


def _unreadable_record_remedy(finding: Mapping[str, Any]) -> str:
    """The remedy one unreadable review record's duty carries.

    The reader distinguishes the two faults in what it reports: a record it
    could not parse was met mid-write, so the remedy reads it again once its
    writer finishes or drops the unfinished file; a record that parses but
    holds entries stating no claim is complete, so the remedy rewrites it or
    resumes the reviewing run, naming how many entries are claimless and the
    fields a claim may use. Waiting on a writer that already finished would
    never change the second fault, and its file parsed, so nothing is waited
    on.
    """
    match = _CLAIMLESS_RECORD_ERROR.search(str(finding.get("error") or ""))
    if match is None:
        return "read it again once its writer finishes, or remove the unfinished file"
    return (
        f"{match.group('count')} claimless finding(s) in this record: rewrite "
        "the record or resume the reviewing run, stating each finding's claim "
        f"under one of {', '.join(FINDING_CLAIM_FIELDS)}"
    )


def _unreadable_record_items(findings: Any) -> list[dict[str, Any]]:
    """One duty-shaped row per finding, naming the path it could not read.

    The row is built in the shape every duty carries, because the checklist
    renders one line per duty: the path is the row's identity, the file's own
    name is its node, and the remedy names the fault the reader reported, told
    apart by :func:`_unreadable_record_remedy`. A finding naming no path is not
    renderable and is left out rather than shown as an empty row.
    """
    rows: list[dict[str, Any]] = []
    if not isinstance(findings, list):
        return rows
    for finding in findings:
        if not isinstance(finding, Mapping):
            continue
        path = str(finding.get("path") or "")
        if not path:
            continue
        row = {
            "kind": _UNREADABLE_RECORD_KIND,
            "run_id": path,
            # The view projects every duty row through its own action form,
            # which names the ids the row concerns; this duty's identity is
            # the path it could not read, so the row states it here. A
            # snapshot reader rebuilds the row from the stored finding with
            # no derivation to project it with, so the builder both sides
            # share is what makes the two rows equal.
            "run_ids": [path],
            "node": Path(path).name,
            "age_seconds": 0,
            "next_command": _unreadable_record_remedy(finding),
        }
        # The writer projects this row through the action form, which stamps
        # the classification; the reader has no projection to run, so the
        # stamp is stated here or the read-back differs from what was written.
        row["owed"] = duty_is_owed(row)
        rows.append(row)
    return rows


def _with_unreadable_records(rows: Any, findings: Any) -> list[dict[str, Any]]:
    """The duty rows with one row per stored finding, and none echoed twice.

    The stored findings are the record of what could not be read, so the rows
    are rebuilt from them and any row of the same kind already in the list is
    dropped: a snapshot written before this rendering, whose list carries no
    such row, and one written after it both read back the same.
    """
    kept = [
        row
        for row in (rows if isinstance(rows, list) else [])
        if not (isinstance(row, Mapping) and row.get("kind") == _UNREADABLE_RECORD_KIND)
    ]
    kept.extend(_unreadable_record_items(findings))
    return kept


# The duty kinds whose obligation ends when the run's live pointer does.
#
# Named as the literals ``reckon.crew.obligations`` spells them, because this
# module must not import that derivation: the hook loads this file by path so
# the prompt path reaches no plan, backend or ledger module. Each kind here
# names an action taken only against the run's own live pointer, so a run whose
# pointer file has been removed has nothing left for the action to act on.
#
# A ``landing-refused`` row is raised only from ``obligations._run_duty_row``
# holding a live pointer and reading the refusal out of that pointer's own
# ``admission_landing``, so a run with no pointer raises no refusal: the
# pointer itself is the evidence, and its removal is the landing the refusal
# was about.
#
# A ``review-ready`` or ``promotable-stale`` row is a promotion duty, the two
# kinds the derivation assigns a reviewed run that is ready to land. Promotion
# itself unlinks the pointer as it writes the run's ledger row, so the duty
# asks for a ``crew complete`` against a run that has already been completed:
# it would be refused, and until it is settled it holds a coordinator's turn
# open over work nobody can do. A run discarded out of the lane loses its
# pointer the same way and leaves the same impossible duty, so the ``stat``
# answers both without reading whether a ledger row or a promotion commit
# recorded the landing — which is what keeps this module free of the ledger
# read its banner forbids.
#
# Every other kind is left alone, whatever its run's pointer state. A hold, a
# refusal or a blocked row names state the run's record still carries after its
# pointer is gone. A missing pointer says nothing about any of them, and hiding
# one on a ``stat`` would be a silent omission rather than a settlement. Two
# kinds are settled on more than the ``stat``: the review duties (see
# :data:`REVIEW_DUTY_KINDS`) and ``worktree-held``, whose tree outlives its run
# and is settled only when the release has an owner (see
# :data:`HELD_WORKTREE_DUTY_KIND`).
#
# ``sweep-failed`` belongs with the pointer kinds because its premise is that
# the run can be observed: the command its row carries is ``crew observe
# --run``, and a run whose pointer has gone has landed, been discarded or been
# reaped, so that command can no longer do anything. The failure record behind
# the row is durable per session, which is why nothing else retired it.
LIVE_POINTER_DUTY_KINDS = frozenset(
    {"landing-refused", "review-ready", "promotable-stale", "sweep-failed"}
)

# The duty kind raised for a retired tree that is still on disk, and the fact
# that settles it without hiding the tree.
#
# A ``worktree-held`` row is the only surface naming a retained tree, so a
# missing pointer does not settle it: the tree outlives the run, and dropping
# the row on that ``stat`` alone would strand the bytes with nothing naming
# them. The row is settled by the release being owned elsewhere. The terminal
# cleanup queue writes an intent per run before it retires the pointer, and a
# run whose intent exists has its release already scheduled, so the duty the
# row names is that queue's work rather than the coordinator's.
HELD_WORKTREE_DUTY_KIND = "worktree-held"

# The duty kinds that describe a run waiting in the queue, and so are owed only
# while its pointer still reads ``queued``.
#
# A queued request's alive pointer carries the phase the duty is about: the
# admission pass launches it by moving that pointer to ``starting`` and then
# ``working``, and the row that named the queue survives in any answer
# computed before the move. A station tick can serve such an answer for
# minutes, so a coordinator obeying it re-dispatches a run that is already
# working -- and the next command such a row publishes is exactly that
# re-dispatch. The phase is read from the pointer when the answer is served,
# one read per row, which settles it whatever the answer's age.
QUEUED_POINTER_DUTY_KINDS = frozenset(
    {"run-queued", "queued-awaiting-session", "queued-contract-refused"}
)

# The duties of a run whose current head is owed a review, and the two facts
# that settle them at the answer's own read time. A station can hold an answer
# for minutes, and both facts move inside them: the run releases its live
# pointer when it lands or ends, leaving no tree to review, and its pointer
# records a dispatch when a review of that head is started, leaving nothing
# missing. A ``review-queued`` row is the same duty in its wait -- the lane
# refused one attempt as paused, or accepted a review run it has not launched --
# so it is settled by the same two facts, as is a queued row whose review the
# reflex has since dispatched.
REVIEW_MISSING_DUTY_KIND = "review-missing"
REVIEW_QUEUED_DUTY_KIND = "review-queued"
REVIEW_DUTY_KINDS = frozenset({REVIEW_MISSING_DUTY_KIND, REVIEW_QUEUED_DUTY_KIND})

# The pointer fields that record a review dispatch, one per rubric: a figure
# review is recorded beside the text review rather than in its place. Spelled
# here rather than imported from the mirrored derivation module for the reason above --
# this file is loaded by path, so it may reach no derivation.
REVIEW_DISPATCH_FIELDS = ("review_dispatch", "figure_review_dispatch")

#: The statuses a dispatch entry carries once a review run stands for its head:
#: ``dispatched`` for one the reflex launched, and ``queued`` for one it put in
#: the lane's queue — the request the admission pass owns until a lane sells it
#: a seat. Either status names a review that exists, so a held ``review-missing``
#: row naming the same head is contradicted and must not be served; every other
#: status (a refused, skipped or withdrawn attempt, a lane that composed no run)
#: leaves the review owed and keeps the duty.
REVIEW_DISPATCH_STARTED_STATUSES = frozenset({"dispatched", "queued"})

# The duties a run's own current pointer answers beyond the phases above, and
# the state that settles each. A station tick computes these rows from the
# fleet as it read at one instant and serves the same answer for as long as the
# tick runs, so a pointer that moved inside that window leaves a row whose
# premise the pointer has already contradicted.
#
# * a ``review-ready`` or ``promotable-stale`` row offers the promotion of a
#   delivered run, and a promotion is taken only on a run whose pointer reads
#   complete;
# * a ``blocked`` or ``review-missing`` row was raised from a manifest, and a
#   run resumed after that manifest was written owes neither, because the
#   resume carried it onto a new attempt.
#
# The readings are the pointer's own fields, so neither needs a ledger read or
# a derivation module. A pointer that states no phase states no move, so it is
# read the way an unreadable one is: the row keeps the evidence it was raised
# on. A ``review-queued`` row has no reading here; the review duties settle it
# above, where its own two facts are read.
PROMOTION_DUTY_KINDS = frozenset({"review-ready", "promotable-stale"})
RESUME_ANSWERED_DUTY_KINDS = frozenset({"blocked", REVIEW_MISSING_DUTY_KIND})
POINTER_ANSWERED_DUTY_KINDS = PROMOTION_DUTY_KINDS | RESUME_ANSWERED_DUTY_KINDS

#: The phase a run's pointer reads once its worker has delivered, and the only
#: phase a promotion is taken on.
COMPLETE_POINTER_PHASE = "complete"

#: The phases a run's pointer carries while an attempt is running it. The
#: pre-spawn spellings are the ones the launcher and the resume door write
#: before the worker's first stream line, so a resumed run reads as working
#: from the instant its new attempt starts rather than from its first output.
WORKING_POINTER_PHASES = frozenset(
    {"working", "starting", "launching", "launcher", "dispatching"}
)

# A pointer file present but unreadable is not evidence that its run left the
# phase, so the duty it raised stands.
_UNREADABLE_POINTER = object()


def _live_pointer_document(run_id: str) -> Any:
    """A run's live pointer as stored now, ``None``, or a sentinel.

    ``None`` means no live pointer remains; :data:`_UNREADABLE_POINTER` means
    one is there and cannot be read as a JSON object, so nothing here may
    conclude anything about the run from it.
    """
    try:
        text = live_pointer_path(run_id).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return _UNREADABLE_POINTER
    try:
        document = json.loads(text)
    except ValueError:
        return _UNREADABLE_POINTER
    if not isinstance(document, Mapping):
        return _UNREADABLE_POINTER
    return document


def _live_pointer_phase(run_id: str) -> Any:
    """The phase a run's live pointer reads now, or a sentinel.

    ``None`` means no live pointer remains, which for a queued duty is the
    request leaving the queue by any route; :data:`_UNREADABLE_POINTER` means
    one is there and cannot be parsed, so nothing here may conclude it moved.
    """
    document = _live_pointer_document(run_id)
    if document is None or document is _UNREADABLE_POINTER:
        return document
    return str(document.get("phase") or "")


def _same_revision(left: Any, right: Any) -> bool:
    """Whether two spellings name the same commit, abbreviated or full.

    The shared spelling is one rule and lives in the review-subject module,
    which this file may not import while the hook loads it by path.
    """
    left = str(left or "").strip().lower()
    right = str(right or "").strip().lower()
    if not left or not right:
        return False
    return left == right or left.startswith(right) or right.startswith(left)


def _review_dispatch_for_head(document: Mapping[str, Any], head: Any) -> bool:
    """Whether the run's pointer records a standing review dispatch for ``head``.

    A dispatch entry is written for every attempt, so only a status that names
    a review the fleet holds stands for one: ``dispatched`` for a launch, and
    ``queued`` for a review run the lane accepted and has not launched yet —
    the reflex queues one when no producer can launch it, and the admission
    beside it, so the review exists and the duty naming a dispatch is
    contradicted either way. A refusal, a skip or a withdrawal leaves the
    review still owed, and those are the entries a duty must keep naming; so
    does a lane that composed no review run at all. The entry must also name
    the head the duty names: an entry recording no head cannot be shown to
    cover this duty's head, and neither can one whose head the duty does not
    carry, so both keep the duty. Reading a headless entry as covering every
    head would settle a duty on a dispatch that may have read a different
    revision entire.
    """
    for field in REVIEW_DISPATCH_FIELDS:
        entry = document.get(field)
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("status") or "") not in REVIEW_DISPATCH_STARTED_STATUSES:
            continue
        if not str(entry.get("run_id") or ""):
            continue
        dispatched_head = entry.get("head")
        if not head or not dispatched_head:
            continue
        if not _same_revision(head, dispatched_head):
            continue
        return True
    return False


def _review_duty_survives_read(row: Mapping[str, Any]) -> bool:
    """Whether a review duty still holds at this read.

    False when the run has no live pointer, or when that pointer records a
    review dispatched for the head the duty names. An unreadable pointer keeps
    the duty, as it does everywhere else here: a file that cannot be read is
    not evidence the condition moved.
    """
    run_id = str(row.get("run_id") or "")
    if not run_id:
        return True
    document = _live_pointer_document(run_id)
    if document is None:
        return False
    if document is _UNREADABLE_POINTER:
        return True
    return not _review_dispatch_for_head(document, row.get("head"))


def _resume_instant(document: Mapping[str, Any]) -> datetime | None:
    """The newest instant this run is known to have been resumed, or None.

    Two pointer slots carry one and a reader needs whichever is newest: the
    revision a resume replaced is stamped with the current attempt's start, and
    the sweep's automatic lift stamps its own. Reading one alone would misdate
    a resume the other recorded.
    """
    stamps: list[datetime] = []
    for key in ("resume_superseded_head", "auto_resume"):
        slot = document.get(key)
        if isinstance(slot, Mapping):
            stamp = _parse_instant(slot.get("at"))
            if stamp is not None:
                stamps.append(stamp)
    return max(stamps, default=None)


def _resume_answers_the_manifest(document: Mapping[str, Any]) -> bool:
    """Whether this run was resumed after the manifest its row was read from.

    A row naming a blocker or a missing review is built from a manifest, and a
    resume carries the run past that attempt onto a new one. The pointer states
    both halves: it reads a working phase, and it carries a resume instant
    later than that manifest's own write. A run whose manifest was rewritten
    after the resume is the new attempt's own record, so the comparison fails
    there and the row stands until the derivation reads the manifest.
    """
    if str(document.get("phase") or "") not in WORKING_POINTER_PHASES:
        return False
    resumed_at = _resume_instant(document)
    if resumed_at is None:
        return False
    manifest = str(document.get("manifest_path") or "")
    if not manifest:
        return False
    try:
        written_at = datetime.fromtimestamp(Path(manifest).stat().st_mtime, tz=UTC)
    except OSError:
        return False
    return resumed_at > written_at


#: Duty kinds that are listed for a reader but name no action this session can
#: run, so they are never counted as owed and never hold a stop open: a review
#: the reflex already queues or runs, a request the lane's admission pass will
#: start, a run that pass could launch and did not, an index lag belonging to
#: the project, a scope held by another run, a resumed repair round, a route the
#: picker defaulted, a review record caught mid-write, and a disk reading the
#: sampler has not published. The vocabulary lives with the snapshot because the
#: derivation and the prompt hook both read it here: the hook loads this module
#: by path and must not import the derivation.
NON_BLOCKING_DUTY_KINDS = frozenset(
    {
        "review-queued",
        "review-in-flight",
        "run-queued",
        "run-stalled",
        "index-lags-head",
        "scope-held",
        "repair-round",
        "route-defaulted",
        "unreadable-review-record",
        "node-disk-stale",
        "node-disk-missing",
        "node-disk-unreadable",
    }
)


def duty_is_owed(row: Mapping[str, Any]) -> bool:
    """Whether this duty is a debt the session can discharge.

    A duty whose kind is in :data:`NON_BLOCKING_DUTY_KINDS` names a wait no
    action of the session shortens: it is listed so a reader sees it, but it is
    never counted as owed. Informational rows describe work without assigning
    it to this session and are excluded by the same predicate. A review an
    armed reflex owns is the same wait until
    the window that reflex promises has passed, because until then dispatching
    it by hand duplicates work already under way.
    """
    if row.get("informational") is True:
        return False
    if str(row.get("kind") or "") in NON_BLOCKING_DUTY_KINDS:
        return False
    if str(row.get("review_owner") or "") != "reflex":
        return True
    window = row.get("reflex_window_seconds")
    if not isinstance(window, (int, float)) or isinstance(window, bool):
        return True
    age = row.get("age_seconds")
    if not isinstance(age, (int, float)) or isinstance(age, bool):
        age = 0
    return age >= window


def owed_count(rows: Iterable[Mapping[str, Any]]) -> int:
    """How many of these rows are duties a session owes, waits excluded."""
    return sum(1 for row in rows if duty_is_owed(row))


def _owed_count(rows: Iterable[Any]) -> int:
    """How many rows are debts, through this module's one classification."""
    return owed_count(rows)


def _recounted(payload: Mapping[str, Any], kept: list[Any]) -> dict[str, Any]:
    """The payload carrying ``kept`` as its duties, with its summary recounted."""
    summary = payload.get("summary")
    summary = dict(summary) if isinstance(summary, Mapping) else {}
    summary["count"] = _owed_count(kept)
    summary[_OLDEST_AGE_SECONDS] = max(
        (int(row.get(_AGE_SECONDS) or 0) for row in kept if isinstance(row, Mapping)),
        default=0,
    )
    return {**payload, "obligations": kept, "summary": summary}


_PLAN_REVIEW_UNANSWERED_KIND = "plan-review-unanswered"
#: The plan-review row field naming, per stored review file, the ids it owed.
PLAN_REVIEW_FINDINGS_BY_RECORD = "findings_by_record"


def _still_unanswered(path: str, owed: Sequence[str]) -> list[str] | None:
    """The ids in ``owed`` the review record at ``path`` still leaves unanswered.

    ``None`` means the record cannot be read now, which is not evidence that
    anything was answered, so the caller keeps what the snapshot carried. An
    answer is a ``responses`` entry keyed by the finding's id, as the answer
    command writes it.
    """
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, Mapping):
        return None
    responses = record.get("responses")
    answered = (
        {str(key).strip() for key in responses}
        if isinstance(responses, Mapping)
        else set()
    )
    return [finding for finding in owed if str(finding).strip() not in answered]


def _without_answered_plan_reviews(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The payload without the plan-review findings answered since it was taken.

    The unanswered findings are derived on the station's tick, and an answer
    recorded after that tick is invisible to the snapshot until the next one,
    so a coordinator who has just answered every finding stays blocked on them.
    Each row names the stored review file every finding was read from; those
    files are re-read here, one small read per review, and a finding whose
    answer is now stored is dropped. A row with nothing left is dropped whole; a
    row with fewer findings is recounted and its command names one still owed.
    """
    items = payload.get("obligations") or ()
    kept: list[Any] = []
    changed = False
    for item in items:
        if not (
            isinstance(item, Mapping)
            and str(item.get("kind") or "") == _PLAN_REVIEW_UNANSWERED_KIND
            and isinstance(item.get(PLAN_REVIEW_FINDINGS_BY_RECORD), Mapping)
        ):
            kept.append(item)
            continue
        by_record: dict[str, list[str]] = {}
        moved = False
        for path, owed_ids in item[PLAN_REVIEW_FINDINGS_BY_RECORD].items():
            owed = [str(finding) for finding in owed_ids or ()]
            remaining = _still_unanswered(str(path), owed)
            if remaining is None:
                remaining = owed
            if remaining != owed:
                moved = True
            if remaining:
                by_record[str(path)] = remaining
        if not moved:
            kept.append(item)
            continue
        changed = True
        remaining_ids = [finding for ids in by_record.values() for finding in ids]
        if not remaining_ids:
            continue
        row = dict(item)
        row[PLAN_REVIEW_FINDINGS_BY_RECORD] = by_record
        old_ids = [str(finding) for finding in item.get("finding_ids") or ()]
        row["finding_ids"] = remaining_ids
        row["unanswered_count"] = len(remaining_ids)
        row["reason"] = (
            f"{len(remaining_ids)} unanswered finding(s) on the stored review of "
            f"plan {row.get('plan') or ''}"
        )
        command = str(row.get("next_command") or "")
        if old_ids and f"--answer {old_ids[0]} " in command:
            row["next_command"] = command.replace(
                f"--answer {old_ids[0]} ", f"--answer {remaining_ids[0]} ", 1
            )
        kept.append(row)
    if not changed:
        return dict(payload)
    return _recounted(payload, kept)


def without_departed_run_duties(payload: Mapping[str, Any]) -> dict[str, Any]:
    """A held payload minus the duties its runs have already moved past.

    A duty of one of :data:`LIVE_POINTER_DUTY_KINDS` names a held run through
    state only its live pointer carries or an action only its live pointer can
    perform, so a run whose pointer file has been removed has landed or ended
    and owes nothing. The answer that still names it was computed before the
    removal, when that pointer was there; a station can hold such an answer for
    as long as its tick runs, which is minutes. One ``stat`` per such duty
    answers it at read time.

    A duty of one of :data:`QUEUED_POINTER_DUTY_KINDS` is owed only while its
    :func:`_live_pointer_phase` still reads the phase the duty names, which for
    every one of them is ``queued``. A run the pass launched, discarded or
    stalled out has left that phase even though its pointer is alive, so the
    row is dropped on the phase rather than on the pointer's existence.

    A review duty -- ``review-missing`` or ``review-queued`` -- is settled on
    either of two facts read now: the run has released its live pointer, so no
    tree is left to review; or that pointer records a review dispatched for the
    head the duty names, so the review is neither missing nor still waiting. A
    review owed is owed against a tree that still exists and that no dispatch
    has yet read.

    Two further readings settle a row against the run's own current pointer. A
    ``review-ready`` or ``promotable-stale`` row offers the promotion of a
    delivered run, and a promotion is taken only on a run whose pointer still
    reads ``complete``. A ``blocked`` or ``review-missing`` row was raised from
    a manifest, and a run resumed after that manifest was written owes neither,
    because the resume carried it onto a new attempt. A pointer carrying no
    phase states no move, so the row stands.

    A ``worktree-held`` duty is settled on two facts read now: the run's live
    pointer is gone, and the terminal cleanup queue holds an intent for it. The
    first alone settles nothing, because the tree outlives the run and the row
    is the only surface naming it; the second is the release having an owner.

    A ``plan-review-unanswered`` row names the stored review file each of its
    findings was read from, and those files are re-read: a finding answered
    since the answer was computed is dropped, so an answer settles its duty as
    soon as it is stored rather than on the station's next tick.

    A duty of any other kind is kept, whatever its pointer state: its evidence
    is a ledger record or nothing at all -- a hold, a refusal, a blocked run or
    a tree still held -- so a missing pointer says nothing about it. That
    includes a duty that
    names no run. The summary is recomputed so the header counts the rows
    actually shown.
    """
    payload = _without_answered_plan_reviews(payload)
    rows = payload.get("obligations")
    if not isinstance(rows, list):
        return dict(payload)
    kept: list[Any] = []
    dropped = False
    phases: dict[str, Any] = {}
    documents: dict[str, Any] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            kept.append(row)
            continue
        run_id = str(row.get("run_id") or "")
        kind = str(row.get("kind") or "")
        if (
            run_id
            and kind == HELD_WORKTREE_DUTY_KIND
            and not live_pointer_path(run_id).exists()
            and cleanup_intent_path(run_id).is_file()
        ):
            dropped = True
            continue
        if (
            run_id
            and kind in LIVE_POINTER_DUTY_KINDS
            and not live_pointer_path(run_id).exists()
        ):
            dropped = True
            continue
        if run_id and kind in REVIEW_DUTY_KINDS and not _review_duty_survives_read(row):
            dropped = True
            continue
        if run_id and kind in QUEUED_POINTER_DUTY_KINDS:
            if run_id not in phases:
                phases[run_id] = _live_pointer_phase(run_id)
            phase = phases[run_id]
            if phase is None:
                dropped = True
                continue
            if phase is not _UNREADABLE_POINTER and phase != "queued":
                dropped = True
                continue
        if run_id and kind in POINTER_ANSWERED_DUTY_KINDS:
            if run_id not in documents:
                documents[run_id] = _live_pointer_document(run_id)
            document = documents[run_id]
            if isinstance(document, Mapping):
                phase = str(document.get("phase") or "")
                if (
                    kind in PROMOTION_DUTY_KINDS
                    and phase
                    and phase != COMPLETE_POINTER_PHASE
                ):
                    dropped = True
                    continue
                if kind in RESUME_ANSWERED_DUTY_KINDS and _resume_answers_the_manifest(
                    document
                ):
                    dropped = True
                    continue
        kept.append(row)
    if not dropped:
        return dict(payload)
    summary = payload.get("summary")
    summary = dict(summary) if isinstance(summary, Mapping) else {}
    summary["count"] = _owed_count(kept)
    summary[_OLDEST_AGE_SECONDS] = max(
        (int(row.get(_AGE_SECONDS) or 0) for row in kept if isinstance(row, Mapping)),
        default=0,
    )
    return {**payload, "obligations": kept, "summary": summary}


def live_payload(document: Mapping[str, Any], *, now: datetime | None = None) -> dict:
    """The stored snapshot as the derived payload, ages recomputed at read time.

    This is the shape :func:`reckon.crew.obligations.obligations` returns, so a
    reader hands a fresh snapshot to the formatting it already has, and it
    carries one row per input the sweep could not read so that formatting names
    each skipped path. Ages are recomputed against the read instant, which is
    what keeps a snapshot from showing a frozen age however long it has been on
    disk.
    """
    instant = _utc_now() if now is None else now
    payload = {
        key: value for key, value in document.items() if key not in _SNAPSHOT_KEYS
    }
    retained = payload.get("stale")
    if isinstance(retained, Mapping):
        retained = dict(retained)
        try:
            stored_at = float(retained["stored_at"])
        except (KeyError, TypeError, ValueError):
            pass
        else:
            retained["age_seconds"] = round(
                max(0.0, instant.timestamp() - stored_at), 3
            )
        payload["stale"] = retained
    for key in ("obligations", "acknowledged"):
        rows = payload.get(key)
        if isinstance(rows, list):
            payload[key] = [_row_with_age(row, instant) for row in rows]
    summary = payload.get("summary")
    if isinstance(summary, Mapping):
        summary = dict(summary)
        since = summary.pop(_OLDEST_AGE_SINCE, None)
        if since is not None:
            summary[_OLDEST_AGE_SECONDS] = _age_in_seconds(since, instant)
        payload["summary"] = summary
    payload["obligations"] = _with_unreadable_records(
        payload.get("obligations"), document.get(_FINDINGS)
    )
    return payload


# ── Writer ──────────────────────────────────────────────────────────────────


def document_for(
    payload: Mapping[str, Any],
    *,
    computed_at: datetime,
    stream_offset: int,
    producer: Mapping[str, Any],
    findings: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """The payload as a snapshot carries it, plus its producer and provenance.

    The derived fields are carried as the derivation returns them; only the
    ages are stored as the instant they are measured from, so a reader never
    reads a frozen count. The findings name the inputs the sweep could not
    read, so a reader sees them beside the duties rather than losing them with
    the files.
    """
    document = payload_measured_from(payload, computed_at=computed_at)
    document["computed_at"] = _iso(computed_at)
    document["stream_offset"] = int(stream_offset)
    document["producer"] = {
        "pid": producer.get("pid"),
        "pid_start_time": producer.get("pid_start_time"),
        "started_at": producer.get("started_at"),
        "code_stamp": producer.get("code_stamp"),
    }
    document[_FINDINGS] = [dict(row) for row in findings]
    return document


def write_snapshot(
    project: str,
    session: str,
    document: Mapping[str, Any],
) -> Path:
    """Publish one complete snapshot, removing the temporary on any failure."""
    from reckon._store import write_atomically

    path = snapshot_path(project, session)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()
    write_atomically(path, lambda handle: handle.write(payload), binary=True)
    return path


# ── Producer sweep ──────────────────────────────────────────────────────────


@dataclass
class _SweepMemory:
    """What one project's producer remembers between its sweeps."""

    identity: dict[str, tuple[int, int]]
    checked_at: datetime
    published_at: datetime


_SWEEPS: dict[str, _SweepMemory] = {}


def _directory_identity(directories: Iterable[Any]) -> dict[str, tuple[int, int]]:
    """The stat identity of every directory under the given roots.

    Judged per directory rather than per file. Every writer that changes these
    trees replaces a file rather than editing it in place — plans and review
    records are written to a temporary and renamed over the original — so adding,
    removing or replacing a file moves its containing directory's own stat; and
    a directory's stat is one call however many files it holds. Reading the tree
    this way makes the sweep's change check cost the number of directories it
    watches rather than the number of files under them, which on this project's
    state tree is eight thousand files against four thousand directories.

    The plan the obligation derivation parses is read by the plan-state cache,
    which this identity tells which of the watched directories moved; that cache
    stats a directory's files only when the directory itself has moved.

    A ``runs`` directory directly under one of the roots is not walked. Its
    files change whenever a run records anything, and those changes reach the
    producer as pointer transitions already, so walking them would spend the
    sweep's stat budget on a trigger that carries no new event.
    """
    identity: dict[str, tuple[int, int]] = {}

    def visit(directory: Path) -> None:
        try:
            metadata = directory.stat()
        except OSError:
            return
        identity[str(directory)] = (metadata.st_ino, metadata.st_mtime_ns)
        try:
            with os.scandir(directory) as entries:
                children = sorted(
                    (entry for entry in entries if entry.name != _RUNS_DIRNAME),
                    key=lambda entry: entry.name,
                )
        except OSError:
            return
        for entry in children:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            visit(directory / entry.name)

    for directory in directories:
        root = Path(directory)
        if not root.is_dir():
            continue
        visit(root)
    return identity


def _derivation_module():
    """The obligations derivation, imported where it is used and not before."""
    from reckon.crew import obligations as module

    return module


def _ledger_module():
    """The ledger, imported where it is used and not before."""
    from reckon import ledger as module

    return module


def _process_signal_module():
    """The process table's reader, imported where it is used and not before.

    The module carries the region that pins one walk of the table for the
    length of a derivation, reached here rather than through the derivation
    module so the region is opened by the sweep's own entry point.
    """
    from reckon.crew import process_signal as module

    return module


def _review_head_module():
    """The reviewed-head resolution's own module, imported where it is used.

    The module carries the region that resolves each live run's reviewed head
    once; it is reached here rather than through the recovery package so that
    one region spans a whole derivation and its slices.
    """
    from reckon.crew import recovery_review_dispatch as module

    return module


@dataclass
class FleetState:
    """The fleet inputs one sweep's per-session payloads share.

    A project's obligations are mostly a property of the fleet — every live
    pointer classified once, the ledger read once, each run's review looked up
    once — and only the slicing is per session. Deriving these once per sweep
    rather than once per session is what keeps a sweep proportional to the
    fleet instead of to the fleet multiplied by the sessions reading it.
    """

    project: str
    now: datetime
    config: Mapping[str, Any]
    grace: float
    floors: Mapping[str, Any]
    rows: list[dict[str, Any]]
    pointers: dict[str, Mapping[str, Any]]
    acknowledged: dict[str, dict[str, Any]]
    reviews_in_flight: dict[str, set[str]]
    sub_floor: dict[str, list[dict[str, Any]]]
    held_worktrees: dict[str, list[dict[str, Any]]]
    unreconciled: dict[str, int]
    findings: list[dict[str, str]]
    merged_sections: dict[str, list[dict[str, Any]]] = dataclass_field(
        default_factory=dict
    )
    # Stored plan reviews whose findings still await an answer, sliced by the
    # session that owns them. They are derived once per sweep here for the same
    # reason the other fleet inputs are: the plan-review store and the plan
    # states are read once, and each session's payload takes its own slice.
    plan_review_findings: dict[str, list[dict[str, Any]]] = dataclass_field(
        default_factory=dict
    )
    unlanded_source: list[dict[str, Any]] = dataclass_field(default_factory=list)
    # The refusals an ended dispatcher left behind, and the project's sessions a
    # live process still carries. Both are a property of the fleet, derived once
    # here so a sweep reads the harness's session records once rather than once
    # per session it publishes.
    orphaned_refusals: list[dict[str, Any]] = dataclass_field(default_factory=list)
    orphan_live_sessions: set[str] = dataclass_field(default_factory=set)
    # One reading of the promotion request directory for the whole sweep. A
    # slice that builds its own would decode every request once per session.
    promotion_index: Any = None


def fleet_state(project: str, *, now: datetime | None = None) -> FleetState:
    """Derive a sweep inside one shared open-run population."""
    from reckon.crew.open_run_index import read_scope

    with read_scope():
        return _derive_fleet_state(project, now=now)


def _derive_fleet_state(project: str, *, now: datetime | None = None) -> FleetState:
    """Derive everything a sweep's per-session payloads are sliced from.

    The derivation opens the three regions its readers share: one run index
    built once for every ledger read inside it, one resolution of each live
    run's reviewed head and tree that the classifier, the derivation and its
    slices all read, and one walk of the process table that every liveness read
    inside the derivation answers from. A derivation nested in a sweep joins the
    regions already open, so the slices the sweep builds afterwards read what
    the derivation resolved.

    The process-table region is what keeps a refresh of a loaded node
    proportional to the fleet rather than to the fleet multiplied by its pass
    time: every live pointer is classified here, and the environment reach a
    dead-looking pointer costs would otherwise list ``/proc`` once per pointer
    once the pass outlasts a beat.
    """
    ledger_module = _ledger_module()
    head_module = _review_head_module()
    processes_module = _process_signal_module()
    with (
        processes_module.process_table_walk_once(),
        ledger_module.index_reuse(),
        head_module.review_heads_resolve_once(),
    ):
        return _build_fleet_state(project, now=now)


def _build_fleet_state(project: str, *, now: datetime | None = None) -> FleetState:
    """Build the fleet state, inside the regions :func:`fleet_state` opened."""
    module = _derivation_module()
    instant = _utc_now() if now is None else now
    config = module.flight.resolve(project).config
    grace = module.parse_duration(
        str((config.get("fences") or {}).get("unreconciled_run_grace") or "15m")
    )
    reviews_in_flight: dict[str, set[str]] = {}
    pointers: dict[str, Mapping[str, Any]] = {}
    # One listing of the project's live directory answers the derivation's own
    # rows and every reader it reaches, so each pointer file is decoded once
    # for the whole sweep rather than once per duty kind.
    with module.live_pointer_snapshot(project) as listing:
        for pointer in listing:
            session = str(pointer.get("session") or "")
            run_id = str(pointer.get("run_id") or "")
            if run_id:
                pointers[run_id] = pointer
            if session and run_id and module._current_review_in_flight(pointer):
                reviews_in_flight.setdefault(session, set()).add(run_id)
        floors = module.review_dispositions.declared_dimension_floors(config)
        from reckon.crew.section_obligations import merged_section_items_by_session

        # Every review read this sweep makes happens inside the region -- the
        # classified rows, the sub-floor lookup and the held-worktree scan all
        # reach the review store -- so what could not be read is collected here,
        # once, and travels with the state every session's slice is built from. A
        # read outside the region has nobody to name its skips to, so another
        # reader in this process never reaches this sweep's findings. A review
        # read this view memoises replays the skips that read reported, so a
        # derivation here names the same unreadable record a first one did
        # rather than publishing fewer duties than the snapshot beside it.
        with module.review_module.collect_read_failures() as skipped_records:
            # The held-worktree pass reads the ledger's run history, and the
            # utilisation reader the classification below reaches needs a
            # window of that same history. Reading it first is what lets one
            # derivation keep to one index decode; the two reads share no
            # input, so neither answer depends on which ran first.
            held_worktrees = module._held_worktrees_by_session(project, now=instant)
            with module.derivation_history(project):
                from reckon.crew.promotion_requests import request_index

                # One publish reads the request directory once and slices it
                # for every session it serves; deriving the index per slice
                # decoded every request once per session.
                promotion_index = request_index()
                classified_rows = module._classified_rows(project)
                orphaned_refusals, orphan_live_sessions = (
                    module.orphaned_refusal_readings(
                        project,
                        classified=classified_rows,
                        pointers=list(pointers.values()),
                        now=instant,
                    )
                )
                state = FleetState(
                    project=project,
                    now=instant,
                    config=config,
                    grace=grace,
                    floors=floors,
                    rows=classified_rows,
                    pointers=pointers,
                    acknowledged=module._acknowledgements_in_force(
                        project, now=instant
                    ),
                    reviews_in_flight=reviews_in_flight,
                    sub_floor=module._sub_floor_items_by_session(
                        project, floors, now=instant
                    ),
                    held_worktrees=held_worktrees,
                    unreconciled=module.runs.drain_unreconciled_by_session(
                        project, pointers=listing
                    ),
                    findings=[],
                    merged_sections=merged_section_items_by_session(
                        project, list(pointers.values()), now=instant
                    ),
                    unlanded_source=module._unlanded_source_items(project),
                    promotion_index=promotion_index,
                    orphaned_refusals=orphaned_refusals,
                    orphan_live_sessions=orphan_live_sessions,
                )
    state.findings = list(skipped_records)
    state.plan_review_findings = module.plan_review_unanswered_items_by_session(
        project, now=instant
    )
    return state


def _duty_kind(module, row: Mapping[str, Any]) -> str:
    """The duty one classified row owes its session, or the empty string.

    Rows whose evidence is a stored review of the run's current head are built
    through the derivation's own review-duty function instead, so this resolves
    the remaining kinds.
    """
    recovery_classification = str(row.get("recovery_classification") or "")
    if recovery_classification in module.RECOVERY_CLASSIFICATION_DUTY_KINDS:
        return module.RECOVERY_CLASSIFICATION_DUTY_KINDS[recovery_classification]
    return module.CLASSIFICATION_DUTY_KINDS.get(
        str(row.get("classification") or ""), ""
    )


def _upstream_hold_item(
    module,
    row: Mapping[str, Any],
    *,
    pointer: Mapping[str, Any],
    now: datetime,
    phase: str,
    verdicts: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """The duty a request held on its section's refs owes its session.

    It is a waiting duty like a queued request's, built through the same helper
    so the two read alike, and it carries what a queued one cannot: the refs it
    waits on, and which way it is held. A request that is ``awaiting-upstream``
    starts by itself when its last ref lands, so it owes nothing but patience
    and the payload says so. One that is ``blocked-upstream`` will never start
    by itself — a ref it waits on was closed unfinished — so its session is
    told which ref it is and what has to change, rather than left reading a
    waiting row that will not move.

    The refs are read from the pointer the admission pass wrote rather than
    from the plan: the request is held on the refs it was stored with, and a
    plan edited since then must not change what a reader is told it waits on.
    """
    item = module._queued_item(row, placements={}, now=now, verdicts=verdicts)
    waits = list(module.queue_admission.section_waits_for(pointer))
    if waits:
        item["waits"] = waits
    cause = _awaited_run_refusal(waits)
    if cause is not None:
        # A request waiting on a run that a plan fact refuses will never be
        # released by waiting: that run cannot launch until its plan changes. It
        # is told the same cause rather than left reading a section ref.
        item["reason"] = cause["detail"]
        item["next_command"] = cause["next_command"]
        return apply_stuck_verdict(item, pointer, now=now)
    if phase == module.queue_admission.BLOCKED_UPSTREAM_PHASE:
        item["next_command"] = (
            "blocked upstream: a section this request waits on was closed "
            f"unfinished ({', '.join(waits) or 'no ref recorded'}) — "
            "redispatch it once that section lands, or abandon this request"
        )
    elif waits:
        item["next_command"] = "waiting upstream: " + ", ".join(waits)
    return apply_stuck_verdict(item, pointer, now=now)


def _awaited_run_refusal(
    waits: Sequence[str],
) -> dict[str, str] | None:
    """The plan refusal a run this request waits on carries, with its remedy.

    A ``run:`` wait names another queued request. If that request a plan fact
    refuses, this one will never be released however long it waits, so the cause
    is read from the awaited pointer and published on the waiting duty.
    """
    from reckon.crew import runs as runs_module
    from reckon.crew.admission import holds as admission_holds
    from reckon.crew.admission.shared import REQUEST_REF_PREFIX

    for ref in waits:
        if not str(ref).startswith(REQUEST_REF_PREFIX):
            continue
        run_id = str(ref)[len(REQUEST_REF_PREFIX) :].strip()
        if not run_id:
            continue
        try:
            awaited = runs_module.read_pointer(run_id)
        except Exception:  # noqa: BLE001, S112 - an unreadable pointer names nothing
            continue
        failure = (awaited or {}).get("failure")
        if not failure or not admission_holds._is_permanent_launch_refusal(failure):
            continue
        text = admission_holds._failure_text(failure)
        detail, _, remedy = text.partition("; ")
        return {
            "detail": (
                f"waits on run {run_id!r}, whose launch a plan fact refuses: {detail}"
            ),
            "next_command": remedy.strip(),
        }
    return None


def apply_stuck_verdict(
    item: dict[str, Any],
    pointer: Mapping[str, Any],
    *,
    passes: Sequence[Mapping[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Write the one stuck verdict onto the row a coordinator reads.

    The verdict is the drain view's own function, imported lazily here for the
    same reason the derivation imports this module lazily: ``runs`` imports
    this module at module scope, so a module-scope import back would close the
    loop. ``passes`` is the caller's own single read of the verdict log; a
    caller that passes none has the log read through the reader's memo, so a
    view composing many rows still parses it once while every row is judged
    from the same reading.
    """
    from reckon.crew import runs as runs_module

    verdict = runs_module.stuck_verdict(pointer, passes=passes, now=now)
    if verdict is None:
        return item
    item["stuck_kind"] = verdict["kind"]
    item["stuck_reason"] = verdict["reason"]
    item["next_command"] = f"stuck: {verdict['reason']}"
    # A stuck request is not a wait the checklist may count and leave out of the
    # printed lines: it is the one row whose wait cannot resolve. A kind of
    # its own is what puts the reason in the hook's text, which reads the
    # kind to decide whether a row is printed or counted.
    item["kind"] = f"run-{verdict['kind']}"
    return item


def payload_for(state: FleetState, session: str) -> dict[str, Any]:
    """One session's obligations payload, sliced from a derived fleet state.

    The shape and the ordering are :func:`reckon.crew.obligations.obligations`'s
    own, composed from the same helpers the derivation uses, so a slice and a
    derivation over the same files are equal field for field. The state's
    findings are the one addition: each names a record the sweep could not
    read, and travels in the duty list so the reader that formats it names the
    path rather than leaving the reader to open the snapshot store.

    The state's pointers are published as this slice's live snapshot for its
    length, so every per-duty reader below answers from the listing the sweep
    has already taken. Without that publication each review duty listed the
    live directory once per duty — twice, through the duty's own read and the
    review queue it consults — and a sweep cost the number of review duties
    times the live population, which on a fleet of 200 pointers and 60 review
    duties was 122 listings and 24,400 copied records for one sweep.
    """
    module = _derivation_module()
    with module.live_pointer_snapshot(state.project, pointers=state.pointers.values()):
        return _payload_for_state(state, session)


def _payload_for_state(state: FleetState, session: str) -> dict[str, Any]:
    """One session's payload, over the live snapshot :func:`payload_for` publishes."""
    module = _derivation_module()
    in_flight = state.reviews_in_flight.get(session, set())
    items: list[dict[str, Any]] = []
    from reckon.crew.fleet_supervisor import (
        fleet_test_obligations,
        producer_start_failure_obligations,
    )

    items.extend(fleet_test_obligations(state.project, session, now=state.now))
    items.extend(
        producer_start_failure_obligations(
            state.project,
            session,
            now=state.now,
            pointers=state.pointers.values(),
        )
    )
    # A refused request whose dispatcher has ended reaches a live session, from
    # the same reading the derivation uses, so a snapshot and a derivation over
    # the same files list the same orphan.
    items.extend(
        module._orphaned_refusals_for_session(
            state.orphaned_refusals,
            project_live_sessions=state.orphan_live_sessions,
            session=session,
        )
    )
    # Read once, for the first queued row this session owns, from the ordering
    # the admission pass admits by; a session with nothing queued never orders
    # anything.
    queued_placements: dict[str, dict[str, int]] | None = None

    def _queue_placements() -> dict[str, dict[str, int]]:
        """The ordering, resolved for the first row that reads as waiting."""
        nonlocal queued_placements
        if queued_placements is None:
            queued_placements = module.queue_admission.queued_placements(
                list(state.pointers.values()), now=state.now
            )
        return queued_placements

    # Read once for the whole payload, exactly as the derivation reads it once
    # for the whole view, so a slice and the derivation over the same files
    # tell the same request's stall from the same reading.
    verdicts = module.admission_verdicts()
    for row in state.rows:
        charged = module.duty_charge_session(
            row, state.pointers.get(str(row.get("run_id") or ""))
        )
        if charged != session:
            continue
        run_id = str(row.get("run_id") or "")
        classification = str(row.get("classification") or "")
        pointer = state.pointers.get(run_id) or {}
        phase = str(pointer.get("phase") or "")
        if phase in module.queue_admission.WAITING_UPSTREAM_PHASES:
            # A request held on its section's refs owes its session a duty, and
            # the phase is where that is recorded rather than in the
            # classification: the classification word for a request that is
            # neither launching nor finished is built from a phase vocabulary
            # this view does not own, so a phase the vocabulary has not learned
            # yet would leave the request listed nowhere. Reading the phase
            # itself is what keeps a held request on the view, and it is read
            # from the same constants the admission pass moves it by.
            items.append(
                _upstream_hold_item(
                    module,
                    row,
                    pointer=pointer,
                    now=state.now,
                    phase=phase,
                    verdicts=verdicts,
                )
            )
            continue
        if classification in module.REVIEW_CLASSIFICATION_KINDS:
            if (
                classification == "scoring"
                and run_id in in_flight
                and row.get("review_run_phase") != "working"
            ):
                continue
            duty = module._review_duty_item(
                state.project,
                row,
                state.pointers.get(run_id),
                now=state.now,
                grace=state.grace,
            )
            # A run carrying the head its own resume superseded owes nothing
            # for that head, and the derivation returns no duty rather than a
            # stale one; the slice has to drop it too, since the payload is
            # what the reader is handed.
            if duty is not None:
                items.append(duty)
            continue
        if classification == "queued":
            # A queued request is listed as waiting by the derivation, so the
            # slice has to list it too: the row is read through the
            # derivation's own helper, from the same ordering, which is what
            # keeps this payload equal to the derivation field for field — the
            # decision a refusal makes about the row included.
            items.append(
                module._queued_row_item(
                    row,
                    placements=_queue_placements,
                    verdicts=verdicts,
                    pointer=pointer,
                    live_pointers=list(state.pointers.values()),
                    session=session,
                    now=state.now,
                )
            )
            continue
        kind = _duty_kind(module, row)
        if kind:
            items.append(module._live_item(row, kind=kind, now=state.now))
    # One read of the pass history for the whole payload, then one stuck
    # verdict per row, so every row a coordinator reads is judged from the
    # same reading the drain view and the live view judge by.
    from reckon.crew import runs as runs_module

    passes = runs_module.admission_pass_history()
    for item in items:
        pointer = state.pointers.get(str(item.get("run_id") or ""))
        if pointer is not None:
            apply_stuck_verdict(item, pointer, passes=passes, now=state.now)
    items.extend(state.sub_floor.get(session, []))
    items.extend(state.held_worktrees.get(session, []))
    items.extend(state.plan_review_findings.get(session, []))
    items.extend(
        module.plan_review_owed_items(
            state.pointers.values(),
            session=session,
            project=state.project,
            now=state.now,
        )
    )
    items.extend(state.merged_sections.get(session, []))
    from reckon.crew.promotion_requests import failure_obligations

    items.extend(
        failure_obligations(
            state.project, session, now=state.now, index=state.promotion_index
        )
    )
    items.extend(module.session_scratch_items(state.project, session, now=state.now))
    # The project's main checkout is read here exactly as the derivation reads
    # it, through the derivation's own detector rather than a second one, so a
    # session's published payload carries the index-lag notice its stop hook
    # would otherwise never see: the hook reads the snapshot and cannot import
    # the derivation on that path.
    disk_notice = module._node_disk_notice(state.project)
    if disk_notice is not None:
        items.append(disk_notice)
    index_lag = module._index_lag_notice(state.project, now=state.now)
    if index_lag is not None:
        items.append(index_lag)
    items.extend(state.unlanded_source)
    items.extend(_unreadable_record_items(state.findings))
    # One refused landing reaches a session as the lander's refusal and as the
    # promotion request's failure in the same read, and the derivation folds
    # them to one duty; a published slice that kept both would tell the same
    # session a different count.
    items = list(module._one_item_per_run_and_cause(items))
    items, acknowledged = module._partition_acknowledged(items, state.acknowledged)
    items.sort(
        key=lambda item: (
            -int(item["age_seconds"]),
            str(item["run_id"]),
            str(item["kind"]),
        )
    )
    acknowledged.sort(
        key=lambda item: (str(item["until"]), str(item["run_id"]), str(item["kind"]))
    )
    # The derivation owns the duty row's shape, so the slice runs its rows
    # through the same two owners the derivation does rather than restating
    # either: the action form each printed command renders as, and the
    # projection that supplies the section a run was dispatched for and leaves
    # an empty field off the row. A slice that skipped them published duties
    # without a section or an action form while the derivation carried both.
    items = [module._with_action_form(item) for item in items]
    acknowledged = [module._with_action_form(item) for item in acknowledged]
    sections = module.run_section_index([state.pointers.values()])
    summary = {
        "count": module.owed_count(items),
        "oldest_age_seconds": max(
            (int(item["age_seconds"]) for item in items), default=0
        ),
        "unreconciled_runs": module.runs.unreconciled_for_session(
            state.unreconciled, session
        ),
    }
    delivery = module.recovery_classification.delivery_summary(
        state.rows, session=session
    )
    summary.update(
        {key: value for key, value in delivery.items() if key != "remove_pointers"}
    )
    return {
        "project": state.project,
        "session": session,
        "obligations": module.project_run_rows(
            items,
            view="obligations",
            vocabulary=module.DUTY_ROW_FIELDS,
            sections=sections,
        ),
        "acknowledged": module.project_run_rows(
            acknowledged,
            view="obligations",
            vocabulary=module.DUTY_ROW_FIELDS,
            sections=sections,
        ),
        "remove_pointers": delivery["remove_pointers"],
        "summary": summary,
    }


def _report_sweep_failure(project: str, *, session: str) -> None:
    """Log one failed sweep or slice, and let the sweep carry on.

    A review record, a pointer or a stream can be met mid-write, and one
    unreadable input must not cost every other session its snapshot: the
    producer's next trigger derives the state again and publishes. The
    traceback goes to the producer's log, so the defect stays visible to a
    reader rather than surfacing only as snapshots that stopped moving.
    """
    detail = f"session {session}" if session else "the fleet state"
    print(
        f"obligation-sweep-failure: {project}: {detail} could not be published",
        file=sys.stderr,
        flush=True,
    )
    traceback.print_exc(file=sys.stderr)


def sweep(
    project: str,
    *,
    sessions: Iterable[str],
    producer: Mapping[str, Any],
    stream_offset: int,
    transition_fired: bool = False,
    state_dirs: Iterable[Any] = (),
    now: datetime | None = None,
) -> list[Path]:
    """Publish every registered session's snapshot when a trigger fires.

    The three triggers are the producer's own: a pointer transition it has
    already detected, a change in a directory under the project's state and plan
    trees, and a floor tick so duties that become due by the passage of time
    appear with no other event. The directory check costs one stat per directory
    rather than one per file, and it is what tells the plan-state cache which
    plan files to re-read. Nothing is written when none fires, and
    the first sweep of a producer always writes, so a session has a snapshot
    from the moment its producer takes the seat.

    Returns the paths written, oldest session first.

    One failure costs only what it touched. A sweep that cannot derive the
    fleet state, or a slice that cannot be built or written, is logged with its
    traceback and the remaining sessions are published; the producer's next
    trigger runs a fresh sweep, so the seat outlives any single exception a
    mid-write file raises.
    """
    instant = _utc_now() if now is None else now
    key = str(snapshot_dir(project))
    memory = _SWEEPS.get(key)
    checked = (
        memory is not None
        and (instant - memory.checked_at).total_seconds()
        < STAT_IDENTITY_INTERVAL_SECONDS
    )
    identity = memory.identity if checked else _directory_identity(state_dirs)
    due = (
        transition_fired
        or memory is None
        or memory.identity != identity
        or (instant - memory.published_at).total_seconds() >= FLOOR_TICK_SECONDS
    )
    if not due:
        _SWEEPS[key] = _SweepMemory(
            identity=identity,
            checked_at=instant if not checked else memory.checked_at,
            published_at=memory.published_at,
        )
        return []

    written: list[Path] = []
    ledger_module = _ledger_module()
    head_module = _review_head_module()
    from reckon.crew import section_obligations

    # The derivation parses the plans whose runs it classifies. It reuses the
    # parse of every plan while the directory holding it has not moved, and a
    # directory's own stat is what says which changed -- the same reading this
    # sweep took to decide it was due. A checked identity is reused from the
    # previous sweep and is up to ten seconds old, so it is handed over as
    # unknown rather than as proof no plan moved; the plan cache then stats the
    # plan files themselves, which is correct but is the cost this path avoids.
    plan_identity = None if checked else identity
    # One region spans the derivation and every session's slice, so the index is
    # built once and each live run's reviewed head is resolved once for the
    # whole sweep rather than once per session that names it.
    with (
        ledger_module.index_reuse(),
        head_module.review_heads_resolve_once(),
        section_obligations.plan_directory_identity(plan_identity),
        _derivation_module().admission_coordinators_shared(),
    ):
        try:
            state = fleet_state(project, now=instant)
        except Exception:  # noqa: BLE001 - one unreadable input costs one sweep
            _report_sweep_failure(project, session="")
        else:
            visible_sessions = {str(session) for session in sessions if session}
            nudge_sessions = _derivation_module().sessions_for_nudges(
                project, getattr(state, "pointers", {}).values()
            )
            for session in sorted(visible_sessions | nudge_sessions):
                try:
                    payload = payload_for(state, session)
                    _derivation_module().schedule_obligation_nudge(payload, now=instant)
                    if session not in visible_sessions:
                        continue
                    document = document_for(
                        payload,
                        computed_at=instant,
                        stream_offset=stream_offset,
                        producer=producer,
                        findings=state.findings,
                    )
                    written.append(write_snapshot(project, session, document))
                except Exception:  # noqa: BLE001 - the sweep answers for every other session
                    _report_sweep_failure(project, session=session)
                    continue
    _SWEEPS[key] = _SweepMemory(
        identity=identity,
        checked_at=instant if not checked else memory.checked_at,
        published_at=instant,
    )
    return written
