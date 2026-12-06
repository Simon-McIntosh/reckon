"""The station's node-local SQLite store.

The station keeps what every consumer of the fleet used to re-derive from the
shared crew home: each live pointer's classified fields, each stream's folded
observation, the dated transition events, the per-subscriber cursors, the
computed obligations and the station's own identity. It is one database per
node, in WAL mode, so a reader on the node reads it without touching GPFS.

The root is the node-local runtime root a session host already resolves
(:func:`reckon.crew.dispatch_watch.session_host_runtime_root`), so the station
and the session host that starts it agree on one directory. A root reached only
through ``TMPDIR`` is refused: ``TMPDIR`` differs per session on this fleet, so
a database there would be a per-session store rather than the node's.

WAL needs shared memory that a network filesystem cannot provide across nodes,
so the root's own mount type is read and any type in
:data:`reckon.host._SHARED_FILESYSTEMS` is refused. A type that cannot be
determined is refused too: the guard fails closed, because it cannot prove such
a root is node-local. The mount type is read directly rather than through
``host._is_node_local``, which accepts the runtime root by path prefix before
it consults the mount type -- and the runtime root is exactly the root this
store uses.

Events are written one file per UTC day under the root's ``events`` directory
and attached for reads, so a day older than the retention window is unlinked
whole and its rows leave with it.

The stat identity stored for a pointer or a stream is
:func:`reckon.file_memo.file_signature`'s, so the station keys a file exactly as
every in-process memo does and a pointer is re-parsed only when that identity
moves.

``StationStoreError`` is this module's own: a refusal here is not a dispatch
refusal, so it joins no entry of :data:`reckon.crew.refusals.DISPATCH_REFUSAL_REMEDIES`.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import uuid
from collections.abc import Iterable, Mapping
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn, Self

from reckon import _backends, file_memo, host, node_runtime
from reckon._timestamps import parse_utc
from reckon.crew import dispatch_watch, recovery
from reckon.crew.run_paths import crew_home

DATABASE_NAME = node_runtime.STATION_DATABASE_NAME
DAY_DIRECTORY = "events"
DAY_FILE_PREFIX = "events-"
DAY_FILE_SUFFIX = ".sqlite3"

# How many bytes before a stream's consumed offset are kept as its tail anchor.
# A stream that grows is re-read from here, so a rewrite whose leading bytes
# changed while its offset stayed put is recognised rather than missed.
ANCHOR_BYTES = 64

# How many stored documents one handle keeps decoded. Each is keyed by the text
# it was decoded from, so a pass decodes a document only when that text moved;
# the station reads the same fleet's documents on every tick, and decoding them
# again was a measured per-tick read of the whole fleet. The cache is cleared
# whole at its bound rather than evicted one entry at a time, because a fleet
# that outgrew it is read once more and the next pass starts clean.
DECODED_DOCUMENTS_LIMIT = 8192

# How many UTC days of events the store keeps. A configuration value: the
# station reads it once and hands it to the store.
RETENTION_DAYS = 7

# Keys the station keeps about itself in the ``station`` table.
HEARTBEAT_KEY = "heartbeat"
CODE_IDENTITY_KEY = "code_identity"
STARTED_AT_KEY = "started_at"
# The name this store gave itself when it was opened, so a reader can tell a
# store it has been reading from a different one opened at the same path. A
# copy of a store carries it; a store created after the last one was lost does
# not, and only the second case means the rows a reader already read are gone.
STORE_IDENTITY_KEY = "store_identity"
EVENT_COUNTER_KEY = "events_counter"
EVENT_GENERATION_KEY = "events_generation"
# The crew home this station reads from. A follower whose own home is not this
# one reads the producer's stream instead: a store built from another home holds
# another fleet's rows, and delivering them would hand a pane a stranger's fleet.
CREW_HOME_KEY = "crew_home"

# A subscriber's place is keyed by the project whose events it reads as well as
# by its audience: a session-less follower uses one audience for every project
# it watches, so the key without the project would give two such followers one
# place, one checkpoint and one history between them.
_CURSOR_TABLE = """CREATE TABLE IF NOT EXISTS cursors (
    project      TEXT NOT NULL DEFAULT '',
    audience     TEXT NOT NULL,
    cursor       INTEGER NOT NULL DEFAULT 0,
    day          TEXT,
    checkpoint   TEXT,
    history      TEXT,
    registration TEXT,
    updated_at   TEXT,
    PRIMARY KEY (project, audience)
);
"""

_SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS pointers (
    path       TEXT PRIMARY KEY,
    signature  TEXT NOT NULL,
    run_id     TEXT,
    project    TEXT,
    session    TEXT,
    phase      TEXT,
    fields     TEXT NOT NULL,
    log_path   TEXT,
    backend    TEXT,
    dialect    TEXT
);
CREATE TABLE IF NOT EXISTS streams (
    path        TEXT PRIMARY KEY,
    inode       TEXT NOT NULL,
    consumed    INTEGER NOT NULL,
    size        INTEGER NOT NULL DEFAULT -1,
    anchor      BLOB,
    fold_state  TEXT NOT NULL,
    observation TEXT NOT NULL
);
"""
    + _CURSOR_TABLE
    + """
CREATE TABLE IF NOT EXISTS obligations (
    session    TEXT PRIMARY KEY,
    changed_at TEXT,
    payload    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS classifications (
    run_id     TEXT PRIMARY KEY,
    path       TEXT NOT NULL,
    reuse_key  TEXT NOT NULL,
    snapshot   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS station (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""
)

_DAY_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY,
    time       TEXT NOT NULL,
    project    TEXT,
    audience   TEXT NOT NULL,
    run        TEXT,
    kind       TEXT,
    from_state TEXT,
    to_state   TEXT,
    detail     TEXT,
    duty       TEXT,
    payload    TEXT
);
CREATE INDEX IF NOT EXISTS events_by_audience ON events (audience, id);
CREATE INDEX IF NOT EXISTS events_by_project ON events (project, id);
"""


class StationStoreError(RuntimeError):
    """The station's store cannot be opened or used as a node-local store."""


class StationLeaseLostError(StationStoreError):
    """The station no longer holds its lease, so it must write nothing here."""


class StoreWriteGuard:
    """The station's right to write, shared by every handle it holds.

    A station that loses its lease mid-tick keeps running for as long as the
    stage it is in takes, and every row it would commit from that point belongs
    beside the successor that now holds the lease. So the loss is marked once,
    on a mark each handle reads before it writes: the tick's own handle and the
    beat thread's, which hold separate connections to the same database and
    would otherwise disagree about whether the station may still write.
    """

    def __init__(self) -> None:
        self._lost = threading.Event()
        self._reason = ""

    def lost(self) -> bool:
        """Whether the station has been marked as having lost its lease."""
        return self._lost.is_set()

    def reason(self) -> str:
        """Why the station lost its lease, or an empty string while it holds it."""
        return self._reason

    def mark_lost(self, reason: str) -> None:
        """Mark the loss. Writes attempted from now on are refused."""
        self._reason = reason
        self._lost.set()

    def check(self) -> None:
        """Refuse a write once the loss is marked."""
        if self._lost.is_set():
            raise StationLeaseLostError(
                self._reason
                or "the station no longer holds its lease; refusing to write"
            )


_UNSET: Any = object()


def _refuse(message: str) -> NoReturn:
    raise StationStoreError(message)


def runtime_root_source(
    *, environ: Mapping[str, str] | None = None, run_user_root: str | Path | None = None
) -> tuple[Path | None, str]:
    """The node-local runtime root and which candidate produced it.

    The candidate order is the session host's, taken from
    :mod:`reckon.crew.dispatch_watch` rather than restated, so the station and
    the host resolve one directory. Only the first two candidates --
    ``$XDG_RUNTIME_DIR`` and then ``/run/user/<uid>`` -- are shared by every
    process on the node; the last, ``TMPDIR``, differs per session.
    """
    return dispatch_watch.session_host_runtime_candidate(
        environ=environ, run_user_root=run_user_root
    )


def filesystem_type(
    root: str | Path, *, mounts: list[tuple[Path, str]] | None
) -> str | None:
    """The mount type covering ``root``, read through the host's own reader.

    Kept as a named function so the mount table can be supplied by a caller
    that has already read it, and so a test can steer the answer to each type
    the guard must refuse.
    """
    table = mounts if mounts is not None else host._mount_table(host.MOUNTINFO_PATH)
    return host._filesystem_type(root, table)


def _refuse_nonlocal_root(root: Path, *, mounts: list[tuple[Path, str]] | None) -> None:
    """Refuse a root that is not proved node-local, naming the path and why."""
    kind = filesystem_type(root, mounts=mounts)
    if kind is None:
        _refuse(
            f"refusing the station's node-local root {root}: its filesystem type "
            "could not be determined from the mount table, so it cannot be proved "
            "node-local, and SQLite WAL needs shared memory only this node provides"
        )
    if kind in host._SHARED_FILESYSTEMS:
        _refuse(
            f"refusing the station's node-local root {root}: it sits on {kind}, a "
            "shared filesystem whose bytes belong to another host, and SQLite WAL "
            "needs shared memory only this node provides"
        )


def _read_pointer_record(path: Path) -> dict[str, Any]:
    """Parse one live pointer's text into its recorded fields.

    A named step rather than an inline ``json.loads``, so a reader can count how
    many times a pointer is actually parsed.
    """
    return json.loads(path.read_text(encoding="utf-8"))


def _pointer_fields(raw: Any) -> Mapping[str, Any]:
    """A stored pointer's fields as a mapping; an unreadable row has none."""
    try:
        record = json.loads(str(raw))
    except ValueError:
        return {}
    return record if isinstance(record, Mapping) else {}


def _unreadable_snapshot(
    record: Mapping[str, Any], error: BaseException
) -> dict[str, Any]:
    """The row a pointer gets when its classification raises.

    One pointer that cannot be classified must not end the pass for every other
    live run, so the raising pointer is recorded as unreadable, naming the
    exception's type and message, and the pass carries on. The row carries the
    same keys a classified snapshot does, so a fold comparing it with the last
    observation of the same run reads it as a state change rather than as a
    row of a different shape.
    """
    run_id = str(record.get("run_id") or "")
    node = record.get("node")
    node = node if isinstance(node, Mapping) else {}
    agent = record.get("agent")
    agent = agent if isinstance(agent, Mapping) else {}
    return {
        "run_id": run_id,
        "node": str(node.get("id") or run_id or "unknown"),
        "project": str(record.get("project") or ""),
        "session": str(record.get("session") or ""),
        "admitted_from": str(record.get("admitted_from") or ""),
        "backend": str(record.get("backend") or "").strip(),
        "model": str(agent.get("model") or "").strip(),
        "effort": str(agent.get("effort") or "").strip(),
        "alias": str(agent.get("alias") or "").strip(),
        "role": str(record.get("role") or ""),
        "lineage": record.get("lineage"),
        "state": "unreadable",
        "classification": "unreadable",
        "recovery_classification": "unreadable",
        # Neither liveness nor a manifest was read: the classification raised
        # before it could establish either, so both stay explicitly None rather
        # than borrowing an answer from the pointer.
        "process_alive": None,
        "liveness_proven": None,
        "needs_help_complete": None,
        # The sentence that reaches a coordinator: the failure's own type and
        # message, so the pointer can be repaired from what the row says.
        "detail": (f"the run could not be classified: {type(error).__name__}: {error}"),
    }


def _read_range(path: Path, offset: int, limit: int | None = None) -> bytes:
    """Read ``limit`` bytes at ``offset``, or to end of file when ``limit`` is None.

    Every byte the store reads from a stream passes through here, so the volume
    it reads per tick is one named step a test can count rather than an
    emergent property of the code below.
    """
    with path.open("rb", buffering=0) as handle:
        handle.seek(offset)
        return handle.read() if limit is None else handle.read(limit)


def _whole_lines(payload: bytes) -> tuple[list[str], int]:
    """Split ``payload`` up to its last whole record, with the bytes consumed."""
    end = payload.rfind(b"\n")
    if end < 0:
        return [], 0
    text = payload[: end + 1].decode("utf-8", errors="replace")
    return text.splitlines(), end + 1


def _day_file_name(day: date) -> str:
    return f"{DAY_FILE_PREFIX}{day.isoformat()}{DAY_FILE_SUFFIX}"


# The operational errors a read of a day file can meet and recover from on its
# own: the file's schema is being written, the file is being unlinked by
# retention, or its writer holds the file this instant.
_READ_RACES = (
    "no such table",
    "database is locked",
    # Both spellings a day file's open can produce: SQLite says "unable to
    # open database file" when it cannot reach one and "unable to open
    # database: <path>" when the attach itself is refused.
    "unable to open database",
)


def _is_a_read_race(error: sqlite3.OperationalError) -> bool:
    text = str(error).lower()
    return any(marker in text for marker in _READ_RACES)


def _day_from_name(name: str) -> date | None:
    """The UTC day a day file's name encodes, or None for a foreign name.

    The day is a calendar date, so the shared parser reads the stamp and the
    name must then be exactly the form that date writes. A stamp carrying a
    time or a zone parses through the shared parser but does not round-trip,
    which keeps the accepted names identical to the ones ``_day_file_name``
    writes rather than widening the domain to every instant.
    """
    if not name.startswith(DAY_FILE_PREFIX) or not name.endswith(DAY_FILE_SUFFIX):
        return None
    stamp = name[len(DAY_FILE_PREFIX) : -len(DAY_FILE_SUFFIX)]
    parsed = parse_utc(stamp)
    if parsed is None or parsed.date().isoformat() != stamp:
        return None
    return parsed.date()


class StationStore:
    """One node's station store: the schema, its day files and its readers."""

    def __init__(
        self,
        root: Path,
        *,
        retention_days: int = RETENTION_DAYS,
        guard: StoreWriteGuard | None = None,
    ) -> None:
        self.root = Path(root)
        self.retention_days = int(retention_days)
        self.guard = StoreWriteGuard() if guard is None else guard
        self.database = self.root / DATABASE_NAME
        self.day_directory = self.root / DAY_DIRECTORY
        self._connection: sqlite3.Connection | None = None
        # The decoded text of each stored document this handle has read, keyed
        # by the document's kind and identity. A tick reads the same pointer
        # fields, stored verdicts and fleet image on every pass, and only the
        # documents that moved are decoded again.
        self._decoded_documents: dict[tuple[str, str], tuple[str, Any]] = {}
        # The device and inode of the database file this handle opened, so a
        # reader can tell that the store at this path was replaced under it.
        self._database_identity: tuple[int, int] | None = None

    @classmethod
    def at_runtime_root(
        cls,
        *,
        environ: Mapping[str, str] | None = None,
        run_user_root: str | Path | None = None,
        mounts: list[tuple[Path, str]] | None = None,
        retention_days: int = RETENTION_DAYS,
    ) -> StationStore:
        """Open a store at the node-local runtime root, refusing a root it cannot prove.

        Two roots are refused beside a shared mount: one reached only through
        ``TMPDIR``, which differs per session, and one whose mount type cannot
        be determined.
        """
        root, source = runtime_root_source(environ=environ, run_user_root=run_user_root)
        if root is None:
            _refuse(
                "no node-local runtime root is available: neither XDG_RUNTIME_DIR, "
                "/run/user/<uid>, nor TMPDIR resolves to a directory"
            )
        if source == "scratch":
            _refuse(
                f"refusing the station's node-local root {root}: it is reached only "
                "through TMPDIR, which differs per session on this node, so a store "
                "there would be per-session rather than the node's"
            )
        _refuse_nonlocal_root(root, mounts=mounts)
        return cls(root, retention_days=retention_days)

    # ── connection and schema ────────────────────────────────────────────

    def connect(self) -> sqlite3.Connection:
        """Open (or return) the store's connection, creating schema once."""
        if self._connection is not None:
            return self._connection
        self.root.mkdir(parents=True, exist_ok=True)
        self.day_directory.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            self.database, check_same_thread=False, timeout=30.0
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.executescript(_SCHEMA)
        self._ensure_stream_columns(connection)
        self._ensure_pointer_columns(connection)
        self._ensure_cursor_columns(connection)
        connection.commit()
        self._connection = connection
        self._database_identity = self.database_identity()
        self._ensure_station_identity()
        return connection

    def _decoded_document(self, kind: str, identity: str, text: str) -> Any:
        """The decoded form of one stored document, decoded only when it moved.

        ``kind`` and ``identity`` name the document — a pointer's path, a run's
        id, a project's fleet image — and ``text`` is what the store holds for
        it now. A tick reads these documents on every pass, and one whose text
        is unchanged is the same document: decoding it again was a per-tick
        read of the whole fleet that answered nothing new.
        """
        key = (kind, identity)
        kept = self._decoded_documents.get(key)
        if kept is not None and kept[0] == text:
            return kept[1]
        value = json.loads(text)
        if len(self._decoded_documents) >= DECODED_DOCUMENTS_LIMIT:
            self._decoded_documents.clear()
        self._decoded_documents[key] = (text, value)
        return value

    def _remember_decoded(
        self, kind: str, identity: str, text: str, value: Any
    ) -> None:
        """Keep a document this handle wrote already decoded.

        A document the store itself just wrote was decoded before it was
        written, so recording it here is what keeps a pass from decoding its
        own output back on the next tick.
        """
        if len(self._decoded_documents) >= DECODED_DOCUMENTS_LIMIT:
            self._decoded_documents.clear()
        self._decoded_documents[(kind, identity)] = (text, value)

    def database_identity(self) -> tuple[int, int] | None:
        """The device and inode of the database file at this store's path now.

        ``None`` when the path holds no file, which names no store rather than a
        replaced one: the station may not have created its new one yet.
        """
        try:
            status = self.database.stat()
        except OSError:
            return None
        return (status.st_dev, status.st_ino)

    def reconnect_if_replaced(self) -> bool:
        """Reopen the store when the file at its path is no longer the one opened.

        The store is node-local, so a runtime directory that was re-created
        leaves a long-lived reader holding a connection to an unlinked
        database. The station's new file is a different inode at the same path,
        and ``PRAGMA data_version`` -- which moves only when another connection
        commits to the database *this* connection has open -- never moves again,
        so a generation gate reading it answers "nothing moved" for the reader's
        whole life. Reopening is what lets it see the store that is there.

        The probe is one ``stat`` beside the pragma the gate already pays for. A
        file that is absent names no replacement, so nothing is reopened and the
        next poll asks again.
        """
        current = self.database_identity()
        if current is None or current == self._database_identity:
            return False
        self.close()
        self.connect()
        return True

    @staticmethod
    def _ensure_stream_columns(connection: sqlite3.Connection) -> None:
        """Add the columns a store written before them lacks, keeping its rows."""
        columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(streams)").fetchall()
        }
        if "size" not in columns:
            connection.execute(
                "ALTER TABLE streams ADD COLUMN size INTEGER NOT NULL DEFAULT -1"
            )
        if "anchor" not in columns:
            connection.execute("ALTER TABLE streams ADD COLUMN anchor BLOB")

    @staticmethod
    def _ensure_pointer_columns(connection: sqlite3.Connection) -> None:
        """Add the fold's own columns to a store written before them.

        A tick naming the streams it must fold read each pointer's fields to
        learn the stream and the dialect to read it in, so a tick over an
        unchanged fleet decoded the whole fleet's fields again for an answer it
        already held. The three scalars the fold needs are columns, written
        beside the fields by the one pass that decodes them -- the pointer's own
        ingest, which happens only when the pointer moved. Rows written before
        these columns existed are decoded here, once, so a store already on disk
        never pays that decode per tick.
        """
        columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(pointers)").fetchall()
        }
        added = False
        if "log_path" not in columns:
            connection.execute("ALTER TABLE pointers ADD COLUMN log_path TEXT")
            added = True
        if "backend" not in columns:
            connection.execute("ALTER TABLE pointers ADD COLUMN backend TEXT")
            added = True
        if "dialect" not in columns:
            connection.execute("ALTER TABLE pointers ADD COLUMN dialect TEXT")
            added = True
        if not added:
            return
        for row in connection.execute("SELECT path, fields FROM pointers").fetchall():
            record = _pointer_fields(row["fields"])
            connection.execute(
                "UPDATE pointers SET log_path = ?, backend = ?, dialect = ? "
                "WHERE path = ?",
                (
                    str(record.get("log_path") or ""),
                    record.get("backend"),
                    record.get("dialect"),
                    str(row["path"]),
                ),
            )

    @staticmethod
    def _ensure_cursor_columns(connection: sqlite3.Connection) -> None:
        """Give the cursors table the shape callers read, keeping its rows.

        A store written before cursors were keyed by project cannot gain a
        primary key by ``ALTER TABLE``, so its table is rebuilt: the rows move
        into the current shape under an empty project, and the table they came
        from is dropped. Columns a row grew later are added in place, which
        keeps a store written before them readable without a rebuild.
        """
        columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(cursors)").fetchall()
        }
        if "project" not in columns:
            kept = [
                name
                for name in (
                    "cursor",
                    "day",
                    "checkpoint",
                    "history",
                    "registration",
                    "updated_at",
                )
                if name in columns
            ]
            connection.execute("ALTER TABLE cursors RENAME TO cursors_before_projects")
            connection.execute(_CURSOR_TABLE)
            if kept:
                # The only interpolation is a list of column names taken from
                # the table's own PRAGMA output, filtered against a fixed tuple.
                names = ", ".join(kept)
                connection.execute(
                    f"INSERT INTO cursors (project, audience, {names}) "  # noqa: S608
                    f"SELECT '', audience, {names} FROM cursors_before_projects"
                )
            connection.execute("DROP TABLE cursors_before_projects")
            return
        for name, kind in (
            ("day", "TEXT"),
            ("checkpoint", "TEXT"),
            ("history", "TEXT"),
            ("registration", "TEXT"),
        ):
            if name not in columns:
                connection.execute(f"ALTER TABLE cursors ADD COLUMN {name} {kind}")

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def __enter__(self) -> Self:
        self.connect()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _ensure_station_identity(self) -> None:
        connection = self.connect()
        now = _utc_now()
        for key, value in (
            (STARTED_AT_KEY, now),
            (CODE_IDENTITY_KEY, _code_identity()),
        ):
            connection.execute(
                "INSERT OR IGNORE INTO station (key, value) VALUES (?, ?)", (key, value)
            )
        seed = self._opening_sequence(connection)
        for key in (EVENT_COUNTER_KEY, EVENT_GENERATION_KEY):
            connection.execute(
                "INSERT OR IGNORE INTO station (key, value) VALUES (?, ?)",
                (key, "0" if seed is None else str(seed)),
            )
        connection.execute(
            "INSERT OR IGNORE INTO station (key, value) VALUES (?, ?)",
            (STORE_IDENTITY_KEY, uuid.uuid4().hex),
        )
        connection.commit()

    def _opening_sequence(self, connection: sqlite3.Connection) -> int | None:
        """The id a store with no counter yet opens at, or None when it has one.

        A new store's first event is numbered after the highest id its day files
        hold. The counter lives in the main database and the events live in one
        day file per day, so a store whose database was lost while its day files
        survived would otherwise number its first event below the ids already
        written, collide with one of them on the day file's primary key, and
        leave every reader's cursor -- an id in that space -- naming a row it
        had already read.
        """
        held = connection.execute(
            "SELECT 1 FROM station WHERE key = ?", (EVENT_COUNTER_KEY,)
        ).fetchone()
        if held is not None:
            return None
        highest = 0
        for path in self.day_files():
            try:
                with closing(sqlite3.connect(str(path), timeout=1.0)) as day:
                    found = day.execute(
                        "SELECT COALESCE(MAX(id), 0) FROM events"
                    ).fetchone()
            except sqlite3.Error:
                continue
            if found is not None:
                highest = max(highest, int(found[0] or 0))
        return highest

    def station_value(self, key: str) -> str | None:
        if key == HEARTBEAT_KEY:
            from reckon.crew.obligation_snapshot import _station_markers

            return _station_markers(self.connect()).get(key)
        row = (
            self.connect()
            .execute("SELECT value FROM station WHERE key = ?", (key,))
            .fetchone()
        )
        return None if row is None else str(row["value"])

    def set_station_value(self, key: str, value: str) -> None:
        self.guard.check()
        connection = self.connect()
        connection.execute(
            "INSERT INTO station (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        connection.commit()

    def heartbeat(self, *, now: datetime | None = None) -> None:
        self.set_station_value(HEARTBEAT_KEY, (now or datetime.now(tz=UTC)).isoformat())

    # ── ingestion ────────────────────────────────────────────────────────

    def rebuild(self, *, home: str | Path | None = None) -> None:
        """Rebuild the store from the crew home, discarding what it held."""
        self.guard.check()
        connection = self.connect()
        for table in ("pointers", "streams"):
            connection.execute(f"DELETE FROM {table}")  # noqa: S608 - a fixed table name
        connection.commit()
        self.tick(home=home)

    def tick(self, *, home: str | Path | None = None) -> None:
        """Discover the crew home's live pointers and streams and ingest what moved.

        A pointer is parsed only when its ``file_memo.file_signature`` has moved
        against the stored one; a stream is read only past its stored offset.
        """
        self.guard.check()
        root = Path(home) if home is not None else crew_home()
        present = set((root / "live").glob("*.json"))
        for path in sorted(present):
            self.ingest_pointer(path)
        connection = self.connect()
        connection.executemany(
            "DELETE FROM pointers WHERE path = ?",
            [
                (row["path"],)
                for row in self.pointer_rows()
                if Path(row["path"]) not in present
            ],
        )
        connection.commit()
        for stream, record in self._pointer_streams(root).items():
            self.ingest_stream(stream, record=record)
        self.heartbeat()

    def _pointer_streams(self, home: Path) -> dict[Path, dict[str, Any]]:
        """Every stream named by a pointer already ingested, with the fold's scalars.

        One query answers both the stream paths and the backend and dialect each
        pointer was ingested under, so this pass decodes no stored document at
        all; the scalars ride beside the stream into :meth:`ingest_stream`. A
        fold that scanned the stored pointers again for each stream it read
        decoded the whole fleet's fields once per stream -- the pass that set a
        tick's peak -- for a lookup this pass already answers.
        """
        streams: dict[Path, dict[str, Any]] = {}
        rows = self.connect().execute(
            "SELECT path, run_id, log_path, backend, dialect FROM pointers "
            "ORDER BY path"
        )
        for row in rows:
            recorded = str(row["log_path"] or "").strip()
            if recorded:
                candidate = Path(recorded)
            elif row["run_id"]:
                candidate = home / "runs" / str(row["run_id"]) / "stream.jsonl"
            else:
                continue
            if candidate not in streams:
                streams[candidate] = {
                    "backend": row["backend"],
                    "dialect": row["dialect"],
                }
        return streams

    def pointer_is_current(self, path: Path) -> bool:
        """Whether the stored signature matches the pointer's identity now.

        The signature is compared as the text it was stored as, not decoded
        back into a list: both sides are ``json.dumps`` of the same integers, so
        the comparison answers the same question without a decode per pointer
        per tick -- which is what a tick over an unchanged fleet was paying.
        """
        try:
            signature = list(file_memo.file_signature(path))
        except OSError:
            return False
        row = (
            self.connect()
            .execute("SELECT signature FROM pointers WHERE path = ?", (str(path),))
            .fetchone()
        )
        return row is not None and str(row["signature"]) == json.dumps(signature)

    def ingest_pointer(self, path: Path) -> bool:
        """Parse and store one pointer, returning whether it was re-parsed."""
        self.guard.check()
        if self.pointer_is_current(path):
            return False
        try:
            signature = list(file_memo.file_signature(path))
        except OSError:
            return False
        try:
            record = _read_pointer_record(path)
        except (OSError, ValueError):
            return False
        self._write_pointer_row(path, signature, record)
        return True

    def _write_pointer_row(
        self, path: Path, signature: list[int], record: Mapping[str, Any]
    ) -> None:
        connection = self.connect()
        connection.execute(
            "INSERT INTO pointers (path, signature, run_id, project, session, phase, "
            "fields, log_path, backend, dialect) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET signature = excluded.signature, "
            "run_id = excluded.run_id, project = excluded.project, "
            "session = excluded.session, phase = excluded.phase, "
            "fields = excluded.fields, log_path = excluded.log_path, "
            "backend = excluded.backend, dialect = excluded.dialect",
            (
                str(path),
                json.dumps(signature),
                str(record.get("run_id") or ""),
                str(record.get("project") or ""),
                str(record.get("session") or ""),
                str(record.get("phase") or ""),
                json.dumps(record, sort_keys=True),
                str(record.get("log_path") or ""),
                record.get("backend"),
                record.get("dialect"),
            ),
        )
        connection.commit()

    def ingest_stream(
        self, path: Path, *, record: Mapping[str, Any] | None = None
    ) -> None:
        """Fold one stream from its stored offset, storing the new observation.

        A stream whose size has not moved since the last read is not read at
        all, so a trailing partial record waits for the bytes that complete it
        rather than being re-read every tick. A grown stream is checked against
        the tail anchor stored beside its offset before the new bytes are read;
        a stream whose inode changed, whose size is below its consumed offset
        or below its stored last-read size, or whose anchor no longer matches
        is folded from its start, so a rewrite is refolded rather than folded
        on top of bytes that no longer exist.

        ``record`` is the pointer whose fields name this stream's backend, as
        :meth:`tick` already decoded it. A caller holding no record is answered
        by a scan of the stored pointers, which is what a tick over the whole
        fleet must never do once per stream.
        """
        self.guard.check()
        try:
            info = path.stat()
        except OSError:
            return
        connection = self.connect()
        row = connection.execute(
            "SELECT inode, consumed, size, anchor, fold_state FROM streams "
            "WHERE path = ?",
            (str(path),),
        ).fetchone()
        inode = str(info.st_ino)
        size = int(info.st_size)
        consumed = 0
        state: Mapping[str, Any] | None = None
        prefix = b""
        if row is not None and str(row["inode"]) == inode:
            stored_consumed = int(row["consumed"])
            stored_size = int(row["size"])
            stored_anchor = bytes(row["anchor"] or b"")
            if size == stored_size:
                return
            if size >= stored_consumed and size >= stored_size:
                prefix = self._anchor_before(path, stored_consumed)
                if prefix == stored_anchor:
                    consumed = stored_consumed
                    state = json.loads(str(row["fold_state"])) or None
        payload = _read_range(path, consumed) if size > consumed else b""
        lines, advanced = _whole_lines(payload)
        observation = self._fold_stream(path, lines, state, record=record)
        new_consumed = consumed + advanced
        anchor = (prefix + payload[:advanced])[-ANCHOR_BYTES:]
        connection.execute(
            "INSERT INTO streams (path, inode, consumed, size, anchor, fold_state, "
            "observation) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET inode = excluded.inode, "
            "consumed = excluded.consumed, size = excluded.size, "
            "anchor = excluded.anchor, fold_state = excluded.fold_state, "
            "observation = excluded.observation",
            (
                str(path),
                inode,
                new_consumed,
                size,
                anchor,
                json.dumps(observation.stream_state, sort_keys=True),
                json.dumps(observation.as_dict(), sort_keys=True),
            ),
        )
        connection.commit()

    def _anchor_before(self, path: Path, offset: int) -> bytes:
        """The bytes immediately before ``offset``, up to one anchor's length."""
        start = max(0, offset - ANCHOR_BYTES)
        return _read_range(path, start, offset - start)

    def _fold_stream(
        self,
        path: Path,
        lines: Iterable[str],
        state: Mapping[str, Any] | None,
        *,
        record: Mapping[str, Any] | None = None,
    ) -> Any:
        if record is None:
            record = self._pointer_for_stream(path)
        dialect = str(record.get("dialect") or "claude").strip() or "claude"
        return _backends.observe_stream(
            backend_name=str(record.get("backend") or dialect),
            backend={"command": dialect, "dialect": dialect},
            lines=lines,
            state=state,
        )

    def _pointer_for_stream(self, path: Path) -> dict[str, Any]:
        for row in self.pointer_rows():
            record = json.loads(str(row["fields"]))
            if str(record.get("log_path") or "") == str(path):
                return record
        return {}

    # ── classification ───────────────────────────────────────────────────

    def _classification_cache(self) -> dict[str, tuple[str, dict[str, Any]]]:
        """The stored verdicts, keyed as the producer's reuse path keys them."""
        cache: dict[str, tuple[str, dict[str, Any]]] = {}
        for row in self.classification_rows():
            passed = row.get("reuse_key")
            snapshot = row.get("snapshot")
            if not isinstance(passed, str) or not isinstance(snapshot, Mapping):
                continue
            cache[str(row["run_id"])] = (passed, dict(snapshot))
        return cache

    def classification_rows(self) -> list[dict[str, Any]]:
        rows = (
            self.connect()
            .execute(
                "SELECT run_id, path, reuse_key, snapshot FROM classifications "
                "ORDER BY run_id"
            )
            .fetchall()
        )
        return [
            {
                "run_id": str(row["run_id"]),
                "path": str(row["path"]),
                "reuse_key": str(row["reuse_key"]),
                "snapshot": dict(
                    self._decoded_document(
                        "verdict", str(row["run_id"]), str(row["snapshot"])
                    )
                ),
            }
            for row in rows
        ]

    def classifications(self) -> dict[str, dict[str, Any]]:
        """Each live run's stored verdict, keyed by its run id."""
        return {
            str(row["run_id"]): row["snapshot"] for row in self.classification_rows()
        }

    def _write_classification(
        self, run_id: str, path: Path, reuse_key: str, snapshot: Mapping[str, Any]
    ) -> None:
        connection = self.connect()
        text = json.dumps(dict(snapshot), sort_keys=True)
        connection.execute(
            "INSERT INTO classifications (run_id, path, reuse_key, snapshot) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(run_id) DO UPDATE SET "
            "path = excluded.path, reuse_key = excluded.reuse_key, "
            "snapshot = excluded.snapshot",
            (run_id, str(path), reuse_key, text),
        )
        connection.commit()
        self._remember_decoded("verdict", run_id, text, dict(snapshot))

    def _drop_absent_classifications(self, present: set[str]) -> None:
        connection = self.connect()
        for row in connection.execute("SELECT run_id FROM classifications").fetchall():
            stored = str(row["run_id"])
            if stored not in present:
                connection.execute(
                    "DELETE FROM classifications WHERE run_id = ?", (stored,)
                )
        connection.commit()

    def classify_tick(
        self,
        *,
        now_seconds: float | None = None,
        stall_seconds: int = 900,
        rows: dict[str, tuple[str, dict[str, Any] | None]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Re-derive each live run's verdict, classifying only the runs that moved.

        ``rows``, when given, receives each run's reuse key and the full
        classification row this pass validated for it, so a later reader in the
        same tick reads a terminal run's duties without classifying it again.

        A run whose classification inputs are unchanged since its stored verdict
        and whose liveness reading is unchanged takes only the quiet-beat
        reading: its silence is recomputed from the stream instant recorded on
        the stored verdict and the clock, through the same stall reading a
        fresh classification uses. A run whose reuse key moved, or whose
        liveness the process table now reads differently, is classified afresh
        once. The stored verdicts are the station's own across passes, so a
        restarted station serves them exactly as the producer's memory does.

        The verdicts are keyed and reused by
        :func:`reckon.crew.recovery_watch._snapshot_reuse_key`, the identity of
        every input a classification is a function of, so the manifest, the
        run's records, the review store and the tree head are covered as well
        as the pointer and the stream. A worker that finishes by writing its
        manifest moves neither its pointer nor its stream, and its delivery is
        still seen on the tick that manifest lands.

        Each pointer is classified under its own guard. A pointer whose
        classification raises is recorded unreadable, carrying the exception's
        type and message on its row, and the pass continues to the rest: one
        unreadable pointer costs its own row and never the station's tick.

        The pass walks the process table at most once. A pointer whose recorded
        pids have gone falls through the liveness read to the environment scan,
        which is answered from a walk of the whole process table, and the
        one-second beat that makes that walk cheap for a poller does not bound
        a pass that classifies a fleet: on a loaded node a pass outlasts many
        beats, so nearly every pointer's liveness read fell in a beat of its
        own and listed ``/proc`` again. One region holds one table for the
        whole pass, so its cost is proportional to the fleet rather than to the
        fleet multiplied by the time the pass takes.
        """
        self.guard.check()
        moment = recovery._utc_seconds() if now_seconds is None else float(now_seconds)
        cache = self._classification_cache()
        verdicts: dict[str, dict[str, Any]] = {}
        present: set[str] = set()
        parsed_rows: list[tuple[Path, Mapping[str, Any]]] = [
            (Path(path), record)
            for path, record in self.pointer_fields().items()
            if record.get("run_id")
        ]
        records = [record for _, record in parsed_rows]
        # Every run classified here reads the review store, so the pass shares
        # one enumeration of each store directory across all of them, as the
        # producer's pass does; per run, the tick grew with runs times store.
        # The process-table region is what keeps a pass that outlasts a beat to
        # one listing of ``/proc`` rather than one per pointer.
        from reckon.crew import process_signal
        from reckon.crew.recovery_memo import _classification_input_tick

        with (
            process_signal.process_table_walk_once(),
            _classification_input_tick(),
        ):
            for path, record in parsed_rows:
                run_id = str(record["run_id"])
                present.add(run_id)
                try:
                    verdict = recovery._watch_snapshot(
                        record,
                        moment=moment,
                        stall_seconds=stall_seconds,
                        cache=cache,
                        pointers=records,
                        rows=rows,
                    )
                except Exception as error:  # noqa: BLE001 - one pointer must not end the tick
                    # A pointer that cannot be classified is recorded unreadable,
                    # naming its failure, and the pass carries on to the rest
                    # instead of ending the tick for every other live run and
                    # taking the station down with it. Nothing is stored for it,
                    # so the next tick classifies it again rather than serving
                    # the error from the store.
                    print(
                        f"station-tick-unreadable: {run_id}: "
                        f"{type(error).__name__}: {error}",
                        file=sys.stderr,
                        flush=True,
                    )
                    verdicts[run_id] = _unreadable_snapshot(record, error)
                    continue
                verdicts[run_id] = verdict
                served = cache.get(run_id)
                if served is not None:
                    self._write_classification(run_id, path, served[0], served[1])
        self._drop_absent_classifications(present)
        return verdicts

    # ── subscribers' cursors ─────────────────────────────────────────────

    def read_cursor(self, project: str, audience: str) -> dict[str, Any]:
        """One subscriber's stored place in one project, or an empty record.

        The row carries everything the pane's poll path needs — its event
        sequence, the UTC day that sequence belongs to, the pane's checkpoint
        and rendered history, and its delivery registration — so a subscriber
        opening under the crew home opens nothing there at all.
        """
        row = (
            self.connect()
            .execute(
                "SELECT project, audience, cursor, day, checkpoint, history, "
                "registration, updated_at FROM cursors "
                "WHERE project = ? AND audience = ?",
                (str(project), audience),
            )
            .fetchone()
        )
        if row is None:
            return {}
        record: dict[str, Any] = {
            "project": str(row["project"]),
            "audience": str(row["audience"]),
            "cursor": int(row["cursor"] or 0),
            "day": row["day"],
            "updated_at": row["updated_at"],
        }
        for key in ("checkpoint", "history", "registration"):
            raw = row[key]
            record[key] = json.loads(str(raw)) if raw else None
        return record

    def cursor_rows(self) -> list[dict[str, Any]]:
        rows = (
            self.connect()
            .execute("SELECT project, audience FROM cursors ORDER BY project, audience")
            .fetchall()
        )
        return [
            self.read_cursor(str(row["project"]), str(row["audience"])) for row in rows
        ]

    def write_cursor(
        self,
        project: str,
        audience: str,
        *,
        cursor: int | None = None,
        day: str | None = None,
        checkpoint: Any = _UNSET,
        history: Any = _UNSET,
        registration: Any = _UNSET,
        at: datetime | None = None,
    ) -> None:
        """Merge one subscriber's place into its row.

        A field left unset keeps what the row holds, so a poll that advances
        only the cursor does not rewrite the pane's checkpoint and history, and
        a field explicitly set to ``None`` clears it.
        """
        self.guard.check()
        existing = self.read_cursor(project, audience)
        values: dict[str, Any] = {
            "cursor": int(existing.get("cursor", 0)) if cursor is None else int(cursor),
            "day": existing.get("day") if day is None else day,
            "checkpoint": (
                existing.get("checkpoint") if checkpoint is _UNSET else checkpoint
            ),
            "history": existing.get("history") if history is _UNSET else history,
            "registration": (
                existing.get("registration") if registration is _UNSET else registration
            ),
            "updated_at": (at or datetime.now(tz=UTC)).astimezone(UTC).isoformat(),
        }
        connection = self.connect()
        connection.execute(
            "INSERT INTO cursors (project, audience, cursor, day, checkpoint, "
            "history, registration, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(project, audience) DO UPDATE SET "
            "cursor = excluded.cursor, day = excluded.day, "
            "checkpoint = excluded.checkpoint, history = excluded.history, "
            "registration = excluded.registration, "
            "updated_at = excluded.updated_at",
            (
                str(project),
                audience,
                values["cursor"],
                values["day"],
                None
                if values["checkpoint"] is None
                else json.dumps(values["checkpoint"], sort_keys=True),
                None
                if values["history"] is None
                else json.dumps(values["history"], sort_keys=True),
                None
                if values["registration"] is None
                else json.dumps(values["registration"], sort_keys=True),
                values["updated_at"],
            ),
        )
        connection.commit()

    def data_version(self) -> int:
        """``PRAGMA data_version`` for this connection, the main database's change mark."""
        return int(self.connect().execute("PRAGMA data_version").fetchone()[0])

    def event_generation(self) -> int:
        """The sequence number of the newest committed event, or 0 before any."""
        return int(self.station_value(EVENT_GENERATION_KEY) or "0")

    # ── readers ──────────────────────────────────────────────────────────

    def pointer_fields(self) -> dict[str, dict[str, Any]]:
        """Each live pointer's decoded fields, keyed by the pointer's path.

        A tick reads every pointer's fields to classify it and again to sort the
        fleet into projects. Both reads decode a row only when its fields text
        differs from the one last decoded, so a pass over an unchanged fleet
        decodes nothing at all: the text a tick stores is rewritten only when
        the pointer itself moved.

        The key is the row's path, and a row that carries none is keyed by its
        run id instead: a caller folding rows it built itself supplies the
        fields and the identity but no path, and the pass reads every row it is
        handed rather than only the rows the store's own query shaped.
        """
        fields: dict[str, dict[str, Any]] = {}
        for row in self.pointer_rows():
            identity = str(row.get("path") or row.get("run_id") or "")
            try:
                kept = self._decoded_document(
                    "pointer", identity, str(row["fields"] or "")
                )
            except ValueError:
                # One unreadable row costs its own pointer and never the pass.
                continue
            if not isinstance(kept, Mapping):
                continue
            fields[identity] = dict(kept)
        return fields

    def pointer_rows(self) -> list[dict[str, Any]]:
        rows = (
            self.connect()
            .execute(
                "SELECT path, signature, run_id, project, session, phase, fields "
                "FROM pointers ORDER BY path"
            )
            .fetchall()
        )
        return [dict(row) for row in rows]

    def stream_rows(self) -> list[dict[str, Any]]:
        rows = (
            self.connect()
            .execute(
                "SELECT path, inode, consumed, size, fold_state, observation "
                "FROM streams ORDER BY path"
            )
            .fetchall()
        )
        return [dict(row) for row in rows]

    def observation_rows(self) -> dict[str, dict[str, Any]]:
        """Each stream's stored observation, keyed by the stream's path."""
        return {
            str(row["path"]): json.loads(str(row["observation"]))
            for row in self.stream_rows()
        }

    # ── computed obligations ─────────────────────────────────────────────

    def write_obligation(
        self, session: str, payload: Mapping[str, Any], *, changed_at: datetime
    ) -> None:
        """Store one session's computed obligations, replacing any earlier row.

        The table is keyed by session, which is the identity the derivation is
        asked for; the project is carried inside the stored payload, so a
        reader can refuse a row written for another project's session of the
        same name rather than serving it.
        """
        self.guard.check()
        connection = self.connect()
        connection.execute(
            "INSERT INTO obligations (session, changed_at, payload) VALUES (?, ?, ?) "
            "ON CONFLICT(session) DO UPDATE SET changed_at = excluded.changed_at, "
            "payload = excluded.payload",
            (
                str(session),
                changed_at.astimezone(UTC).isoformat(),
                json.dumps(dict(payload), sort_keys=True),
            ),
        )
        connection.commit()

    def read_obligation(self, session: str) -> dict[str, Any] | None:
        """One stored row, or None when the session has none."""
        row = (
            self.connect()
            .execute(
                "SELECT session, changed_at, payload FROM obligations WHERE session = ?",
                (str(session),),
            )
            .fetchone()
        )
        if row is None:
            return None
        return {
            "session": str(row["session"]),
            "changed_at": row["changed_at"],
            "payload": json.loads(str(row["payload"]) if row["payload"] else "{}"),
        }

    def obligation_rows(self) -> list[dict[str, Any]]:
        """Every stored obligation row, ordered by session."""
        rows = (
            self.connect()
            .execute(
                "SELECT session, changed_at, payload FROM obligations ORDER BY session"
            )
            .fetchall()
        )
        return [
            {
                "session": str(row["session"]),
                "changed_at": row["changed_at"],
                "payload": json.loads(str(row["payload"]) if row["payload"] else "{}"),
            }
            for row in rows
        ]

    def delete_obligation(self, session: str) -> None:
        """Remove one session's row."""
        self.guard.check()
        connection = self.connect()
        connection.execute("DELETE FROM obligations WHERE session = ?", (str(session),))
        connection.commit()

    # ── events, day files and retention ──────────────────────────────────

    def day_files(self) -> list[Path]:
        if not self.day_directory.is_dir():
            return []
        return sorted(self.day_directory.glob(f"{DAY_FILE_PREFIX}*{DAY_FILE_SUFFIX}"))

    def _day_path(self, day: date) -> Path:
        return self.day_directory / _day_file_name(day)

    def _open_day(self, day: date) -> sqlite3.Connection:
        """One day file's connection, shared by its writer and its readers.

        A day file is written by the station and read by every subscriber on
        the node at once, so it is opened in WAL like the main database: a
        reader attaches the file while the station is appending to it, and in
        the default rollback journal that attach needs a lock the writer holds
        and fails as "database is locked" rather than waiting.
        """
        self.day_directory.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self._day_path(day), timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.executescript(_DAY_SCHEMA)
        columns = {
            str(row["name"]) for row in connection.execute("PRAGMA table_info(events)")
        }
        if "payload" not in columns:
            connection.execute("ALTER TABLE events ADD COLUMN payload TEXT")
            connection.commit()
        return connection

    def write_event(
        self,
        *,
        audience: str,
        at: datetime,
        project: str | None = None,
        run: str | None = None,
        kind: str | None = None,
        from_state: str | None = None,
        to_state: str | None = None,
        detail: str | None = None,
        duty: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> int:
        """Append one event to its UTC day's file, returning its sequence id."""
        self.guard.check()
        moment = at.astimezone(UTC)
        day = moment.date()
        counter = self.connect()
        next_id = int(self.station_value(EVENT_COUNTER_KEY) or "0") + 1
        with closing(self._open_day(day)) as day_connection:
            day_connection.execute(
                "INSERT INTO events (id, time, project, audience, run, kind, from_state, "
                "to_state, detail, duty, payload) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    next_id,
                    moment.isoformat(),
                    project,
                    audience,
                    run,
                    kind,
                    from_state,
                    to_state,
                    detail,
                    duty,
                    json.dumps(dict(payload), sort_keys=True)
                    if payload is not None
                    else None,
                ),
            )
            day_connection.commit()
        counter.execute(
            "UPDATE station SET value = ? WHERE key = ?",
            (str(next_id), EVENT_COUNTER_KEY),
        )
        counter.commit()
        # The generation counter lives in the main database and is committed
        # after the day file, because ``PRAGMA data_version`` moves only for
        # commits to the main database; a subscriber wakes on this value.
        self.set_station_value(EVENT_GENERATION_KEY, str(next_id))
        return next_id

    def recorded_fleet(self, project: str) -> dict[str, dict[str, Any]]:
        """The committed fleet plus launch baselines for newly working runs.

        A project's first observation is inventory. Once its fleet image
        exists, a newly observed working run has started since that image:
        seed it as dispatched so the transition fold emits its launch rather
        than adopting its working verdict as inventory. This uses the stored
        classifications from this tick, without another crew-home read.
        """
        raw = self.station_value(f"fleet:{project}")
        if raw is None:
            return {}
        known = dict(self._decoded_document("fleet", project, raw))
        for run_id, snapshot in self.classifications().items():
            if (
                run_id not in known
                and snapshot.get("project") == project
                and snapshot.get("state") == "working"
            ):
                known[run_id] = {**snapshot, "state": "dispatched"}
        return known

    def recorded_projects(self) -> set[str]:
        """Projects whose previous tick can still contain a departure."""
        return {
            str(row["key"])[len("fleet:") :]
            for row in self.connect().execute(
                "SELECT key FROM station WHERE key LIKE 'fleet:%'"
            )
        }

    def record_tick(
        self,
        project: str,
        events: Iterable[Mapping[str, Any]],
        fleet: Mapping[str, Mapping[str, Any]],
        *,
        at: datetime,
    ) -> None:
        """Commit events, their sequence and the next fleet image in one tick.

        The day file is attached before the transaction starts. A killed writer
        therefore rolls back an unfinished tick and a restarted writer compares
        against the image committed with the last completed one.
        """
        self.guard.check()
        rows = list(events)
        image = json.dumps(dict(fleet), sort_keys=True)
        connection = self.connect()
        with closing(self._open_day(at.astimezone(UTC).date())):
            pass
        connection.execute(
            "ATTACH DATABASE ? AS tick_day",
            (str(self._day_path(at.astimezone(UTC).date())),),
        )
        try:
            connection.execute("BEGIN IMMEDIATE")
            sequence = int(self.station_value(EVENT_COUNTER_KEY) or "0")
            for event in rows:
                sequence += 1
                connection.execute(
                    "INSERT INTO tick_day.events (id, time, project, audience, run, kind, "
                    "from_state, to_state, detail, duty, payload) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        sequence,
                        at.astimezone(UTC).isoformat(),
                        project,
                        event.get("audience") or "*",
                        event.get("run_id"),
                        event.get("event"),
                        event.get("from_state"),
                        event.get("to_state"),
                        event.get("detail"),
                        event.get("duty"),
                        json.dumps(dict(event), sort_keys=True),
                    ),
                )
            connection.execute(
                "UPDATE station SET value = ? WHERE key = ?",
                (str(sequence), EVENT_COUNTER_KEY),
            )
            if rows:
                connection.execute(
                    "UPDATE station SET value = ? WHERE key = ?",
                    (str(sequence), EVENT_GENERATION_KEY),
                )
            connection.execute(
                "INSERT INTO station (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (f"fleet:{project}", image),
            )
            connection.commit()
            # The image this tick committed is one it had already built, so the
            # next pass reads it back without decoding it again.
            self._remember_decoded("fleet", project, image, dict(fleet))
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.execute("DETACH DATABASE tick_day")

    def events(
        self, *, audience: str | None = None, after_id: int = 0
    ) -> list[dict[str, Any]]:
        """Read the events after ``after_id``, attaching each existing day file."""
        return self._read_events(
            after_id=after_id,
            audiences=None if audience is None else (audience,),
        )

    def oldest_day(self) -> date | None:
        """The UTC day of the oldest day file still held, or None when none is."""
        days = [
            day
            for day in (_day_from_name(path.name) for path in self.day_files())
            if day is not None
        ]
        return min(days) if days else None

    def events_for(
        self,
        *,
        project: str,
        audiences: Iterable[str],
        after_id: int = 0,
        from_day: date | None = None,
    ) -> list[dict[str, Any]]:
        """One project's rows for a subscriber, after its cursor.

        Every day file from ``from_day`` onward is attached for the read, so a
        subscriber's cursor and today's file are read together and a file
        written at a UTC rollover joins the query as soon as it exists. A
        caller whose cursor is older than retention passes the oldest held day
        and is served from there.
        """
        return self._read_events(
            after_id=after_id,
            project=project,
            audiences=audiences,
            from_day=from_day,
        )

    def _read_events(
        self,
        *,
        after_id: int = 0,
        project: str | None = None,
        audiences: Iterable[str] | None = None,
        from_day: date | None = None,
    ) -> list[dict[str, Any]]:
        """Read the rows after ``after_id`` from every day file that can be opened.

        One reader serves both callers: ``events`` asks for the whole station or
        one audience, and ``events_for`` narrows to a project and a set of
        audiences from a day onward. The attach, the schema probe that decides
        how the payload is selected, the guard that treats a missing file or a
        missing schema as a race, and the id sort exist once here, so the two
        entry points cannot drift apart.
        """
        connection = self.connect()
        wanted = sorted({str(audience) for audience in audiences or ()})
        collected: list[dict[str, Any]] = []
        for path in self.day_files():
            day = _day_from_name(path.name)
            if day is None or (from_day is not None and day < from_day):
                continue
            try:
                connection.execute("ATTACH DATABASE ? AS day", (str(path),))
            except sqlite3.OperationalError as error:
                # The attach is a read race in its own right: retention can
                # unlink a day file between the listing above and this
                # statement, so the file is gone before there is anything to
                # query. A row written afterwards carries a higher id than the
                # cursor this read advances to, so the next poll reaches it.
                if not _is_a_read_race(error):
                    raise
                continue
            try:
                columns = {
                    str(row["name"])
                    for row in connection.execute("PRAGMA day.table_info(events)")
                }
                payload_column = (
                    "payload" if "payload" in columns else "NULL AS payload"
                )
                parameters: list[Any] = [int(after_id)]
                clauses = ""
                if project is not None:
                    clauses += " AND project = ?"
                    parameters.append(str(project))
                if wanted:
                    placeholders = ", ".join("?" for _ in wanted)
                    clauses += f" AND audience IN ({placeholders})"
                    parameters.extend(wanted)
                # Only fixed column names and placeholder runs are interpolated
                # here; every value a caller supplies is bound below.
                rows = connection.execute(
                    "SELECT id, time, project, audience, run, kind, from_state, "  # noqa: S608
                    f"to_state, detail, duty, {payload_column} FROM day.events "
                    f"WHERE id > ?{clauses}",
                    parameters,
                ).fetchall()
                collected.extend(dict(row) for row in rows)
            except sqlite3.OperationalError as error:
                # A day file exists from the moment its writer opens it and its
                # schema is written a statement later, so a reader can attach
                # it in that window; retention can also unlink one between the
                # listing and the attach. Neither loses a row for good: a row
                # written afterwards carries a higher id than the cursor this
                # read advances to, so the next poll reaches it. Any other
                # failure is the store's own and is raised.
                if not _is_a_read_race(error):
                    raise
                continue
            finally:
                connection.execute("DETACH DATABASE day")
        collected.sort(key=lambda event: int(event["id"]))
        return collected

    def sweep_retention(self, *, now: datetime | None = None) -> list[Path]:
        """Unlink every day file older than the retention window.

        Returns the files removed. The window is measured in whole UTC days
        against ``now``'s own day, so a file survives until its day falls
        outside it.
        """
        self.guard.check()
        today = (now or datetime.now(tz=UTC)).astimezone(UTC).date()
        cutoff = today - timedelta(days=self.retention_days)
        removed: list[Path] = []
        for path in self.day_files():
            day = _day_from_name(path.name)
            if day is None or day >= cutoff:
                continue
            path.unlink()
            removed.append(path)
        return removed


def _utc_now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _code_identity() -> str:
    """The station's code identity: the installed version and the tree it serves."""
    from reckon import __version__

    return f"{__version__}:{Path(__file__).resolve()}"
