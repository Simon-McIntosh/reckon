"""Retire the crew-home state the station has taken over.

Before the station, every project kept its transition log, its followers'
leases, its seat lock and its lease. Those records live under the crew home's
``watch/`` directory and nothing resolves them once the station serves the
project instead: the log is a per-host file a station-fed reader never opens,
and the followers that renewed it are gone with the producer. Reload images
moved out of the crew home too, to the node-local runtime root, so the old
``reload-trees`` tree is a retired path rather than a cache.

One pass lists what may go, prints each path with its size, compresses the
list into a single dated archive under the crew home, and only then removes
exactly that list. Nothing is judged by age alone: a path touched inside the
last hour is refused and left where it is, because a record written moments
ago is a run in flight, not a leftover.
"""

from __future__ import annotations

import os
import shutil
import tarfile
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reckon.crew.run_paths import crew_home

# A path touched inside this window is a live record, whatever the takeover
# says: a producer's log is written between the takeover landing and the next
# reload, and removing it would take the last words of a seat still running.
RECENT_SECONDS = 60 * 60

ARCHIVE_DIRNAME = "archive"
ARCHIVE_PREFIX = "retired-watch-state"

# The retired reload images' home, left behind when the cache moved to the
# node-local runtime root.
RETIRED_RELOAD_TREES = "reload-trees"

KIND_EVENT_LOG = "event-log"
KIND_FOLLOWER_LEASES = "follower-leases"
KIND_SEAT_LOCK = "seat-lock"
KIND_REGISTRATION_TEMPORARY = "registration-temporary"
KIND_RELOAD_TREES = "reload-trees"

# ``.registration.lock`` is the registration's own writer lock, not the seat's
# advisory lock; it is read by name rather than guessed at from a suffix.
_REGISTRATION_LOCK_SUFFIX = ".registration.lock"
_REGISTRATION_TEMPORARY_MARKER = ".registration."

ACTION_REMOVE = "remove"
ACTION_REFUSED = "refused"


def _walk_bytes(path: Path) -> int:
    """Total bytes held by a file or by everything beneath a directory."""
    try:
        if not path.is_dir():
            return path.stat().st_size
    except OSError:
        return 0
    total = 0
    for current, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(current) / name).stat().st_size
            except OSError:
                continue
    return total


def _newest_mtime(path: Path) -> float:
    """The latest modification time in a file or beneath a directory.

    A directory's own mtime moves only when an entry is created or removed, so
    a follower whose lease renews inside a ``.followers`` directory would read
    as old while it is still delivering. The reading walks the tree for that
    reason and reports the newest stamp it finds.
    """
    try:
        newest = path.stat().st_mtime
    except OSError:
        return 0.0
    if not path.is_dir():
        return newest
    for current, _dirs, files in os.walk(path):
        for name in (*files,):
            try:
                newest = max(newest, (Path(current) / name).stat().st_mtime)
            except OSError:
                continue
    return newest


def _watch_entries(watch: Path) -> Iterable[tuple[Path, str]]:
    """Yield every retired path the watch directory holds, with its kind."""
    if not watch.is_dir():
        return
    for path in sorted(watch.iterdir()):
        name = path.name
        if path.is_dir():
            if name.endswith(".followers"):
                yield path, KIND_FOLLOWER_LEASES
            continue
        if name.endswith(".registration.lock"):
            continue
        if name.endswith(".events"):
            yield path, KIND_EVENT_LOG
        elif name.endswith(".lock"):
            yield path, KIND_SEAT_LOCK
        elif ".registration." in name and name.endswith(".tmp"):
            yield path, KIND_REGISTRATION_TEMPORARY


def _candidates(home: Path) -> list[tuple[Path, str]]:
    """Every path a pass may retire, resolved against one crew home."""
    rows = list(_watch_entries(home / "watch"))
    reload_trees = home / RETIRED_RELOAD_TREES
    if reload_trees.is_dir():
        rows.append((reload_trees, KIND_RELOAD_TREES))
    return rows


def _archive_path(home: Path, now: datetime) -> Path:
    """A dated archive name that never overwrites an earlier pass's file.

    Two passes on one day both keep their record: the second takes a numbered
    name rather than replacing the first, because the first is the only copy of
    what it removed.
    """
    directory = home / ARCHIVE_DIRNAME
    stamp = now.strftime("%Y%m%d")
    candidate = directory / f"{ARCHIVE_PREFIX}-{stamp}.tar.gz"
    index = 1
    while candidate.exists():
        candidate = directory / f"{ARCHIVE_PREFIX}-{stamp}-{index}.tar.gz"
        index += 1
    return candidate


def _write_archive(home: Path, paths: list[Path], archive: Path) -> None:
    """Compress exactly ``paths`` into one archive, relative to the crew home."""
    archive.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "w:gz") as bundle:
        for path in paths:
            bundle.add(path, arcname=str(path.relative_to(home)), recursive=True)


def sweep_retired_event_state(
    *,
    apply: bool = False,
    home: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """List, archive and remove the retired watch state under one crew home.

    The dry run reports the exact list with each path's size and says which
    paths are held back, so the operator reads what ``--apply`` would take
    before it takes it. The real pass writes one dated archive under the crew
    home's ``archive/`` first — the archive is the record of what was removed,
    so it is written and closed before the first unlink — then prints and
    removes every listed path. A path whose newest modification is inside
    :data:`RECENT_SECONDS` is refused and left in place in both modes.
    """
    moment = now or datetime.now(tz=UTC)
    crew = (home or crew_home()).resolve()
    rows: list[dict[str, Any]] = []
    removable: list[Path] = []
    cutoff = moment.timestamp() - RECENT_SECONDS
    for path, kind in _candidates(crew):
        newest = _newest_mtime(path)
        row: dict[str, Any] = {
            "path": str(path),
            "kind": kind,
            "bytes": _walk_bytes(path),
            "newest_mtime": datetime.fromtimestamp(newest, tz=UTC).isoformat(),
        }
        if newest > cutoff:
            row["action"] = ACTION_REFUSED
            row["reason"] = "modified within the last hour"
        else:
            row["action"] = ACTION_REMOVE
            removable.append(path)
        rows.append(row)

    archive: Path | None = None
    removed: list[str] = []
    if apply and removable:
        archive = _archive_path(crew, moment)
        _write_archive(crew, removable, archive)
    if apply:
        for row in rows:
            if row["action"] != ACTION_REMOVE:
                continue
            path = Path(row["path"])
            print(f"removing {path} ({row['bytes']} bytes)")
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            row["removed"] = True
            removed.append(str(path))

    return {
        "dry_run": not apply,
        "crew_home": str(crew),
        "archive": str(archive) if archive is not None else None,
        "paths": rows,
        "removed": removed,
        "refused": [row["path"] for row in rows if row["action"] == ACTION_REFUSED],
        "bytes_reclaimable": sum(
            int(row["bytes"]) for row in rows if row["action"] == ACTION_REMOVE
        ),
        "bytes_removed": sum(int(row["bytes"]) for row in rows if row.get("removed")),
    }
