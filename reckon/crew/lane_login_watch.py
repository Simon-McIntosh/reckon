"""A lane whose login refused a launch, recorded so routing can read it.

A worker launch can die before it reaches a model because the lane's stored
login was rejected — the codex refresh token was already used, or the server
answered HTTP 401. That is not a fault of the node and not a worker turn, so it
must not be counted as either. It is a property of the lane, and one refusal is
enough to say the lane cannot serve until someone signs in again.

The record lives under the crew home, keyed by backend, so the dispatcher, the
admit service and the picker read one durable fact rather than each inferring
liveness from the run that happened to fail. It clears when the lane's
credential file changes or when a later launch on that lane writes its first
stream record: both are evidence that the login now works, and neither needs a
person to close the record by hand.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reckon import _backends
from reckon._store import write_atomically
from reckon.crew.run_paths import crew_home
from reckon.node_exclusive_lock import exclusive_lock

LANE_LOGIN_RECORD_NAME = "lane-logins.json"

#: The failure kind a launch writes when the lane's login was rejected. It names
#: the lane's credential rather than the run, because the remedy belongs to the
#: lane: signing it in again fixes every node that would have used it.
LANE_LOGIN_FAILURE_KIND = "lane-login"

#: The two station states a lane's login crossing is announced with. They are
#: the row's ``to_state``, so the station publishes them like any other
#: transition and a follower draws them as a fleet-wide clause.
LANE_LOGIN_DEAD = "lane-login-dead"
LANE_LOGIN_RESTORED = "lane-login-restored"
LANE_LOGIN_STATES = frozenset({LANE_LOGIN_DEAD, LANE_LOGIN_RESTORED})

#: The node cell a fleet-wide lane-login row carries, so a pane reading the
#: row's job column sees what the row is about rather than a run id it has not.
LANE_LOGIN_NODE = "lane-login"

#: The command a person runs to renew each dialect's stored login. The codex
#: incident this record exists for was fixed by ``codex login``; claude's
#: subscription credential is minted by ``claude setup-token``.
_SIGN_IN_COMMANDS = {
    "codex": "codex login",
    "claude": "claude setup-token",
}

#: Sentences a lane's harness prints when its login is rejected. The codex
#: refusal is quoted in full because its wording is the one measured in the
#: incident this record exists for; the HTTP status covers every harness that
#: reports the rejection as a bare status line.
_REFUSAL_MARKERS = (
    "your refresh token was already used",
    "please log out and sign in again",
    "failed to refresh token",
)
_HTTP_AUTH_STATUS = re.compile(r"\b401\b")
_AUTH_WORDS = ("unauthor", "auth", "credential", "token", "login", "sign in")


def _record_path() -> Path:
    return crew_home() / LANE_LOGIN_RECORD_NAME


def _lock_path() -> Path:
    return crew_home() / "locks" / "lane-logins.lock"


def _read_all() -> dict[str, Any]:
    try:
        raw = _record_path().read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, Mapping) else {}


def _write_all(state: Mapping[str, Any]) -> None:
    path = _record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, indent=2, sort_keys=True)
    write_atomically(path, lambda handle: handle.write(payload), fsync=False)


def _matching_line(text: str, marker: str) -> str | None:
    lowered = marker.casefold()
    for line in text.splitlines():
        if lowered in line.casefold():
            return line.strip()
    return None


def login_refusal(stderr: str) -> str | None:
    """The line a harness printed when it rejected the lane's login, or None.

    The codex refusal is matched on its own sentences. A bare HTTP 401 is
    matched only beside a word about authentication, because a 401 in a body a
    worker printed for some other reason says nothing about the login.
    """
    text = stderr or ""
    for marker in _REFUSAL_MARKERS:
        line = _matching_line(text, marker)
        if line is not None:
            return line
    for line in text.splitlines():
        if _HTTP_AUTH_STATUS.search(line) and any(
            word in line.casefold() for word in _AUTH_WORDS
        ):
            return line.strip()
    return None


def _credential_source(dialect: str | None) -> Path | None:
    """The credential file a lane authenticates with, or None for a lane with none."""
    name = (dialect or "").casefold()
    if name == "codex":
        return _backends.codex_auth_source()
    if name == "claude":
        return _backends.claude_credential_source()
    return None


def _fingerprint(path: Path | None) -> dict[str, Any] | None:
    """A content-free identity of the credential file: its size, mtime and inode.

    A replaced or rewritten login changes at least one of these, which is the
    only evidence the record needs to know the operator signed in again. The
    file is never opened or read.
    """
    if path is None:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    return {
        "path": str(path),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "inode": stat.st_ino,
    }


def _credential_changed(record: Mapping[str, Any]) -> bool:
    """Whether the credential the record was written against has since changed."""
    recorded = record.get("credential")
    if not isinstance(recorded, Mapping) or not recorded.get("path"):
        return False
    current = _fingerprint(Path(str(recorded["path"])))
    if current is None:
        return True
    return current != dict(recorded)


def mark_login_dead(
    backend: str,
    *,
    refusal: str,
    run_id: str = "",
    dialect: str | None = None,
    recorded_at: str | None = None,
) -> dict[str, Any]:
    """Record that ``backend``'s login refused a launch.

    The credential fingerprint is taken at the same moment so a later read can
    tell a signed-in lane from the one that failed without re-parsing a harness.
    """
    name = str(backend or "")
    when = recorded_at or datetime.now(UTC).isoformat()
    with exclusive_lock(_lock_path()):
        state = _read_all()
        prior = state.get(name)
        killed: list[str] = []
        if isinstance(prior, Mapping):
            killed = [str(item) for item in (prior.get("killed_runs") or []) if item]
        run = str(run_id or "")
        if run and run not in killed:
            killed.append(run)
        since = when
        if isinstance(prior, Mapping) and prior.get("dead_since"):
            since = str(prior["dead_since"])
        entry = {
            "backend": name,
            "refusal": str(refusal),
            "run_id": str(run_id),
            "killed_runs": killed,
            "dialect": str(dialect or ""),
            "credential": _fingerprint(_credential_source(dialect)),
            "recorded_at": when,
            "dead_since": since,
        }
        state[name] = entry
        _write_all(state)
    return entry


def _clear_locked(state: dict[str, Any], backend: str) -> bool:
    return state.pop(str(backend or ""), None) is not None


def clear_login_dead(backend: str) -> bool:
    """Forget the lane's dead login; True when a record was removed."""
    with exclusive_lock(_lock_path()):
        state = _read_all()
        removed = _clear_locked(state, backend)
        if removed:
            _write_all(state)
    return removed


def record_launch_reached_a_turn(backend: str) -> bool:
    """Clear the lane because a launch on it wrote its first stream record."""
    return clear_login_dead(backend)


def login_state(backend: str) -> dict[str, Any] | None:
    """The lane's dead-login record, or None when the lane is routable.

    A credential change clears the record on the way out, so a lane the operator
    has signed into again is routable without anyone clearing a flag by hand.
    """
    name = str(backend or "")
    with exclusive_lock(_lock_path()):
        state = _read_all()
        entry = state.get(name)
        if not isinstance(entry, Mapping):
            return None
        if _credential_changed(entry):
            _clear_locked(state, name)
            _write_all(state)
            return None
        return dict(entry)


def login_is_dead(backend: str) -> bool:
    """Whether the lane is currently marked login-dead."""
    return login_state(backend) is not None


def login_dead_reason(backend: str) -> str | None:
    """The reason a request waits because the lane's login is dead, or ``None``.

    The routing readers — the picker's candidate scan and the admission pass —
    ask this one question so a lane that cannot authenticate is refused the same
    way wherever work would be sent to it. The reason names the lane and quotes
    the refusal, so a coordinator reading a held request knows which login to
    renew rather than that some lane somewhere is unhappy.
    """
    state = login_state(backend)
    if state is None:
        return None
    name = str(backend or "")
    refusal = str(state.get("refusal") or "").strip()
    detail = f": {refusal}" if refusal else ""
    return (
        f"lane {name!r} has a dead login{detail} — the lane takes no new work "
        "until its credential is renewed"
    )


def dead_lanes() -> dict[str, dict[str, Any]]:
    """Every lane currently marked login-dead, with credential changes applied."""
    cleared: list[str] = []
    answer: dict[str, dict[str, Any]] = {}
    with exclusive_lock(_lock_path()):
        state = _read_all()
        for name, entry in list(state.items()):
            if not isinstance(entry, Mapping):
                continue
            if _credential_changed(entry):
                cleared.append(name)
                continue
            answer[name] = dict(entry)
        for name in cleared:
            state.pop(name, None)
        if cleared:
            _write_all(state)
    return answer


# ── the fleet-wide announcement the station publishes ───────────────────────


def sign_in_command(dialect: str | None) -> str:
    """The command a person runs to renew this dialect's stored login."""
    name = str(dialect or "").casefold()
    command = _SIGN_IN_COMMANDS.get(name)
    if command:
        return command
    return f"{name} login" if name else "sign the lane in again"


def announce(
    project: str,
    *,
    seen: Sequence[str] | None = None,
    append: Callable[[Path, Sequence[Mapping[str, Any]]], None] | None = None,
    dead: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[str]:
    """Fold this tick's login crossings into fleet-wide rows and answer the set.

    ``seen`` is the station's memory of the lanes it last announced: the
    backends whose dead login a pane was told about. A lane dead now that is not in
    ``seen`` writes one row naming it; a lane in ``seen`` that is routable now
    writes one restored row. A lane dead on two passes writes one row, so a
    login that stays broken does not repeat the warning every tick.

    ``dead`` defaults to :func:`dead_lanes`, which already applies a credential
    change as a restore. The rows are appended through ``append`` or the
    project's watch stream, the same writer the station's other broadcasts use.
    """
    current = dict(dead) if dead is not None else dead_lanes()
    previous = {str(name) for name in (seen or ()) if name}
    rows: list[dict[str, Any]] = []
    rows.extend(
        _dead_row(project, name, current[name])
        for name in sorted(current)
        if name not in previous
    )
    rows.extend(
        _restored_row(project, name) for name in sorted(previous - set(current))
    )
    if rows:
        _append_rows(project, rows, append)
    return sorted(current)


def lane_login_clause(event: Mapping[str, Any]) -> str:
    """The clause a lane-login row carries, as the producer composed it."""
    return str(event.get("detail") or "")


def _when(iso: Any) -> str:
    """A failure time as a reader says it: minutes and UTC, or the raw text."""
    text = str(iso or "").strip()
    if len(text) >= 16 and text[10:11] == "T":
        return f"{text[:16].replace('T', ' ')}Z"
    return text or "an unknown time"


def _dead_row(project: str, lane: str, entry: Mapping[str, Any]) -> dict[str, Any]:
    """One row saying the lane's login died, where, what it killed, and the fix."""
    dialect = str(entry.get("dialect") or lane)
    killed = [str(item) for item in (entry.get("killed_runs") or []) if item]
    if not killed and entry.get("run_id"):
        killed = [str(entry["run_id"])]
    killed_text = f"; killed {', '.join(killed)}" if killed else "; killed nothing yet"
    detail = (
        f"lane {lane!r} login dead since {_when(entry.get('dead_since') or entry.get('recorded_at'))}"
        f"{killed_text}; run `{sign_in_command(dialect)}` to sign in again"
    )
    return _row(
        project,
        LANE_LOGIN_DEAD,
        lane,
        detail,
        episode=str(entry.get("dead_since") or ""),
    )


def _restored_row(project: str, lane: str) -> dict[str, Any]:
    """One row saying the lane's login works again and it takes new work."""
    detail = f"lane {lane!r} login restored: the lane takes new work again"
    return _row(project, LANE_LOGIN_RESTORED, lane, detail)


def _row(
    project: str,
    state: str,
    lane: str,
    detail: str,
    *,
    episode: str = "",
) -> dict[str, Any]:
    """One broadcast row moving the pane across a lane's login crossing.

    The row's key is the crossing and the lane, so every project's pass in one
    tick composes it identically and a pane following several projects draws it
    once, through the same shared claim a broadcast lift takes. A dead row also
    carries the episode's start, so a lane that dies again after a restore is a
    fresh row rather than one the pane believes it has already drawn.
    """
    from reckon.crew import lift_watch

    identity = f"{state}:{lane}" + (f":{episode}" if episode else "")
    row = lift_watch._transition_row(
        project,
        kind="transition",
        node=LANE_LOGIN_NODE,
        session="",
        detail=detail,
        previous=None,
        current=state,
        key=identity,
    )
    row["lane"] = lane
    return row


def _append_rows(
    project: str,
    rows: Sequence[Mapping[str, Any]],
    append: Callable[[Path, Sequence[Mapping[str, Any]]], None] | None,
) -> None:
    from reckon.crew import runs

    writer = append if append is not None else runs._append_watch_lines
    writer(runs.watch_stream_path(project), rows)
