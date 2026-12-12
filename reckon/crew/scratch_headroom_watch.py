"""The scratch floor's fleet-wide announcement, drawn before a dispatch refuses.

A dispatch, a resume or a review refuses once free space on the fleet node falls
below the configured floor, and the refusal names the bytes each owner could
reclaim (see :func:`reckon.crew.dispatch_launch.require_worker_scratch_headroom`).
That warning arrives too late to be useful: every session's dispatches stop at
once and none had been told the space was shrinking.

A fleet-wide row is folded into the station's published events when free space
falls below twice the floor, naming the free bytes and the three largest owners
with the sessions that own them. Recovery requires free space strictly more
than a tenth of the floor above that crossing line. The row is drawn on every
session's pane, once per crossing or recovery rather than once per tick, so
readings within the recovery band do not repeat or clear the warning.

The memory is the station's own: the last threshold side it announced. A fresh
station that starts below twice the floor announces on its first pass, because
a session that never saw the crossing still needs the warning; one that starts
above it says nothing, because there is no crossing to announce.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

SCRATCH_FLOOR_CROSSED = "scratch-floor-crossed"
SCRATCH_FLOOR_RECOVERED = "scratch-floor-recovered"
SCRATCH_STATES = frozenset({SCRATCH_FLOOR_CROSSED, SCRATCH_FLOOR_RECOVERED})

#: The last announcement's state. ``BELOW`` retains the warning until free
#: space clears the recovery margin; ``ABOVE`` means it is clear.
BELOW = "below"
ABOVE = "above"

# A state the station has not announced yet is read as clear, so a fleet that is
# already short of space is warned on the station's first pass and a fleet with
# room says nothing.
UNSEEN_STATE = ABOVE

#: How many owners the row names. Three is enough for a reader to act on — the
#: biggest tree, plus the run and the unrelated path beside it — while keeping
#: the clause inside one pane line.
TOP_OWNERS = 3

#: The node cell the broadcast row carries, so a pane reading the row's job
#: column sees what the row is about rather than a run id it does not have.
SCRATCH_NODE = "scratch"

__all__ = [
    "ABOVE",
    "BELOW",
    "SCRATCH_FLOOR_CROSSED",
    "SCRATCH_FLOOR_RECOVERED",
    "SCRATCH_NODE",
    "SCRATCH_STATES",
    "TOP_OWNERS",
    "UNSEEN_STATE",
    "scratch_floor_clause",
    "sweep",
]


def sweep(
    project: str,
    *,
    seen: str | None = None,
    config: Mapping[str, Any] | None = None,
    root: Path | None = None,
    statvfs: Callable[[Path], Any] | None = None,
    now: Any = None,
    append: Callable[[Path, Sequence[Mapping[str, Any]]], None] | None = None,
) -> str:
    """Fold the scratch root's free space into rows and answer the side now seen.

    ``seen`` is the station's memory of the side it last announced, in the shape
    this function returns: ``None`` before the first pass, then :data:`BELOW` or
    :data:`ABOVE`. A reading below twice the floor that is not already ``BELOW``
    writes one crossed row. While ``BELOW``, recovery requires free space
    strictly more than a tenth of the floor above that line; readings within
    the recovery band retain ``BELOW`` and write nothing.

    ``config`` is the resolved flight config whose ``worktree`` section declares
    the floor; omitted, the project's own config is read. An unreadable config
    or root leaves the defaults in place and costs the row nothing beyond the
    clause naming fewer owners, because this is an announcement and must never
    turn a station tick into a traceback.

    ``now`` is the moment the pass runs. Every project's pass in one station
    tick shares it, and it is part of the row's identity: a pane that follows
    several projects reads one row per project for the same crossing, and the
    shared moment is what makes those rows one crossing rather than three. A
    later crossing carries a later moment, so it draws again.
    """
    reading = _headroom(project, config, root=root, statvfs=statvfs)
    free = reading["free_bytes"]
    floor = reading["floor_bytes"]
    threshold = 2 * floor
    previous = UNSEEN_STATE if seen is None else str(seen)
    if previous == BELOW and 10 * (free - threshold) <= floor:
        return BELOW
    state = BELOW if free < threshold else ABOVE
    if state == previous:
        return state
    owners = _largest_owners(root)
    crossing = _crossing_key(threshold, now)
    if state == BELOW:
        row = _row(
            project, SCRATCH_FLOOR_CROSSED, free, floor, threshold, owners, crossing
        )
    elif previous == BELOW:
        row = _row(
            project, SCRATCH_FLOOR_RECOVERED, free, floor, threshold, owners, crossing
        )
    else:
        return state
    _append_rows(project, [row], append)
    return state


def scratch_floor_clause(event: Mapping[str, Any]) -> str:
    """The clause a scratch-floor row carries, as the producer composed it."""
    return str(event.get("detail") or "")


def _headroom(
    project: str,
    config: Mapping[str, Any] | None,
    *,
    root: Path | None,
    statvfs: Callable[[Path], Any] | None,
) -> dict[str, int]:
    """The free bytes and the floor, read through the dispatcher's own measure.

    The refusal and the announcement must agree on the floor, so the figure is
    taken from :func:`reckon.crew.dispatch_launch.worker_scratch_headroom` — the
    one the refusal raises on — rather than restated here. A config that cannot
    be resolved falls back to the shipped defaults through that same helper.
    """
    if config is None:
        config = _resolve_config(project)
    from reckon.crew import dispatch_launch

    if statvfs is None:
        return dispatch_launch.worker_scratch_headroom(config, root=root)
    return dispatch_launch.worker_scratch_headroom(config, root=root, statvfs=statvfs)


def _resolve_config(project: str) -> Mapping[str, Any]:
    """The project's resolved flight config, or an empty mapping when unreadable.

    A station that cannot read the config still announces at the shipped floor
    rather than skipping the row: the defaults are the floor a dispatch uses
    when the config says nothing either.
    """
    from reckon import flight

    try:
        return flight.resolve(project).config
    except Exception:  # noqa: BLE001 - a config failure must not cost the row
        return {}


def _largest_owners(root: Path | None) -> list[dict[str, Any]]:
    """The largest owners under the scratch root, biggest first, at most three."""
    from reckon.crew import dispatch_launch

    owners = dispatch_launch.reclaimable_scratch_by_owner(root)
    ordered = sorted(
        owners, key=lambda owner: int(owner.get("bytes") or 0), reverse=True
    )
    return ordered[:TOP_OWNERS]


def _owner_clause(owner: Mapping[str, Any]) -> str:
    """One owner named plainly: what it is, its bytes, and whose it is."""
    from reckon.crew.summary import _gib

    size = _gib(int(owner.get("bytes") or 0))
    kind = str(owner.get("kind") or "")
    path = str(owner.get("path") or "")
    if kind == "run":
        session = str(owner.get("session") or "")
        whose = f"session {session}" if session else "no live session"
        return f"run {owner.get('run_id')} {size} ({whose})"
    if kind == "lander-tree":
        held = "held" if owner.get("held") else "no holder"
        return f"lander tree {Path(path).name} {size} ({held})"
    return f"{path} {size}"


def _crossing_key(threshold: int, moment: Any) -> str:
    """The identity one crossing carries into the pane's shared claim.

    Every project's pass of one station tick is handed the same moment, so the
    rows they write for that crossing share this key and the pane draws one of
    them. A later crossing is handed a later moment, so its key differs and it
    is drawn even though the threshold it crossed is the same. A caller that
    gives no moment gets the key of the threshold alone, which still collapses
    the rows of one tick when they reach a pane within the claim's own age.
    """
    stamp = ""
    if isinstance(moment, datetime):
        stamp = moment.isoformat()
    elif moment is not None:
        stamp = str(moment)
    return (
        f"scratch-floor:{threshold}:{stamp}" if stamp else f"scratch-floor:{threshold}"
    )


def _row(
    project: str,
    state: str,
    free: int,
    floor: int,
    threshold: int,
    owners: Sequence[Mapping[str, Any]],
    crossing: str,
) -> dict[str, Any]:
    """One broadcast row moving the pane across the doubled floor.

    The row carries no run and no session, so every follower is offered it. Its
    ``lift_id`` is the crossing's identity — the doubled floor and the tick's
    moment — which every project's pass in one tick composes identically, so a
    pane that follows several projects draws the one row once through the same
    shared claim a broadcast lift takes.
    """
    if state == SCRATCH_FLOOR_RECOVERED:
        detail = (
            f"scratch floor recovered: {free} bytes free, above twice the "
            f"{floor}-byte floor ({threshold} bytes)"
        )
    else:
        named = "; ".join(_owner_clause(owner) for owner in owners) or "none found"
        detail = (
            f"scratch floor: {free} bytes free, below twice the {floor}-byte "
            f"floor ({threshold} bytes); largest owners: {named}"
        )
    from reckon.crew import lift_watch

    return lift_watch._transition_row(
        project,
        kind="transition",
        node=SCRATCH_NODE,
        session="",
        detail=detail,
        previous=None,
        current=state,
        key=crossing,
    )


def _append_rows(
    project: str,
    rows: Sequence[Mapping[str, Any]],
    append: Callable[[Path, Sequence[Mapping[str, Any]]], None] | None,
) -> None:
    from reckon.crew import runs

    writer = append if append is not None else runs._append_watch_lines
    writer(runs.watch_stream_path(project), rows)
