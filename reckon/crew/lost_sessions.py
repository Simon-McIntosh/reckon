"""Whether a coordinator session is lost, and since when.

A session's own harness record decides whether it is attended. A follower can
be armed by another session and renew its lease after the owner has ended, so
neither a follower nor a session host overrides an observed harness exit. A
live harness remains attended even when its follower delivers to a file.

For sessions the harness has never recorded, the follower, session-host census
and process readings remain the fallback. Once unattended, the last evidence
of attendance dates the session; a process's start time never dates it.

"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reckon import flight

from . import session_host as _session_host
from .follower_registration import _follower_liveness, follower_lock_path
from .runs import _unattended_seconds, parse_utc

#: How long a session may go unheard before it is read as lost.
DEFAULT_AFTER_HOURS = 72.0

#: The flight block and slot that carry the threshold.
AFTER_HOURS_KEY = "lost_session"
AFTER_HOURS_SLOT = "after_hours"


def lost_session_after_hours(config: Mapping[str, Any] | None = None) -> float:
    """The configured threshold in hours, or the shipped default.

    Zero is honoured: the schema admits it, and an operator who sets it means
    that any session nothing has heard right now is lost. Only a figure the
    schema cannot hold -- a boolean, a non-number, or a negative -- falls back
    to the shipped default, because such a value is a broken layer rather than a
    threshold, and a broken layer must not silently change what the derivation
    does.
    """

    resolved = config if config is not None else flight.resolve().config
    block = resolved.get(AFTER_HOURS_KEY)
    value = block.get(AFTER_HOURS_SLOT) if isinstance(block, Mapping) else None
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return DEFAULT_AFTER_HOURS
    return float(value)


def live_process_sessions(
    sessions: Iterable[str],
    *,
    process_root: Path = Path("/proc"),
    uid: int | None = None,
) -> set[str]:
    """Candidate session ids a live process of this user carries as one argument.

    A coordinator launches its harness with the session id as a whole argument,
    and a resumed worker is launched the same way, so the process table is where
    a session with no follower registration still answers. The match is on whole
    arguments: an id that merely appears inside another argument belongs to no
    launch of this session. The caller and its ancestors are excluded, because
    the process asking the question is never the session it asks about and a
    wrapper may carry the id in its own invocation.

    The walk reaches only processes of this user on this host, the same reach
    the run liveness probe beside it has. One table read answers every candidate
    in ``sessions``, so a pass asking about many sessions pays for one walk.
    """

    candidates = {str(session) for session in sessions if session}
    if not candidates:
        return set()
    from reckon.crew.dispatch_accounting import _ancestor_processes

    ancestry, _names = _ancestor_processes()
    excluded = ancestry | {os.getpid()}
    owner = os.getuid() if uid is None else uid
    found: set[str] = set()
    try:
        entries = list(process_root.iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in excluded:
            continue
        try:
            if entry.stat().st_uid != owner:
                continue
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        for token in raw.split(b"\0"):
            if not token:
                continue
            argument = os.fsdecode(token)
            if argument in candidates:
                found.add(argument)
    return found


def running_sessions(sessions: Iterable[str]) -> set[str]:
    """Which of ``sessions`` are running, by one reading of the fleet.

    The session-host census is the answer: a live host's owner is a live process
    and the harness record names the session that process carries, so a session
    whose host has not yet been asked to follow a project still reads as
    running. A process that carries the id as a whole argument answers beside
    it, which is the reading a session with no host of its own leaves, and is
    the same fact :func:`live_process_sessions` reports alone.

    Every surface that asks whether a session runs reads this one function —
    plan ownership and adoption alike — so two of them cannot disagree about
    the same session. Only the candidates are walked, so a caller that already
    knows which sessions its answer can name pays for those and no others.
    """
    candidates = {str(session) for session in sessions if session}
    if not candidates:
        return set()
    running = _session_host.census_running_sessions() & candidates
    return running | live_process_sessions(candidates - running)


def session_running(session: str) -> bool:
    """Whether one session is running, by the same answer every surface reads."""
    return str(session) in running_sessions([session])


def live_census_pairs() -> set[tuple[str, str]]:
    """Project-and-session pairs a live session host names.

    A census record survives only while the process that owns it lives, so a
    record naming a pair is a session host running now and a coordinator
    process behind it. Its children list every pair, a settled child included,
    so the test is the pair's presence rather than a running follower.
    """

    pairs: set[tuple[str, str]] = set()
    for host in _session_host.live_census():
        for child in host.get("children") or ():
            if not isinstance(child, Mapping):
                continue
            project = str(child.get("project") or "")
            session = str(child.get("session") or "")
            if project and session:
                pairs.add((project, session))
    return pairs


def session_attended(
    project: str,
    session: str,
    *,
    harness_addresses: Mapping[str, Mapping[str, Any]] | None = None,
    harness_ended: bool | None = None,
    live_sessions: set[str] | None = None,
    census_pairs: set[tuple[str, str]] | None = None,
) -> bool | None:
    """True for an attended session, False for an ended harness, else unknown.

    Harness evidence takes precedence over every proxy. Unknown harnesses keep
    the existing follower, host and process fallback; no current evidence leaves
    their historical lease and record clocks to the caller.
    """
    from . import harness_sessions

    if harness_ended is True:
        return False
    addresses = (
        harness_sessions.addresses([session])
        if harness_addresses is None
        else harness_addresses
    )
    reachable = addresses.get(session, {}).get("reachable")
    if reachable is not None:
        return bool(reachable)
    if not session:
        return None
    if _follower_liveness(follower_lock_path(project, session)).get("live"):
        return True
    pairs = live_census_pairs() if census_pairs is None else census_pairs
    if (project, session) in pairs:
        return True
    carries = (
        session in live_sessions
        if live_sessions is not None
        else session in live_process_sessions([session])
    )
    return True if carries else None


def _oldest_record_instant(pointers: Iterable[Mapping[str, Any]]) -> float | None:
    """The oldest live record's own creation instant, or ``None`` if undated.

    A session that never registered a follower has no lease to age, so the store
    dates it from here. The oldest record is the earliest moment the store can
    show the session existed; dating it from the newest would keep a session
    that dispatched once alive for as long as any of its work remains. A record
    carrying no readable creation stamp is skipped rather than read as "now".
    """

    instants: list[float] = []
    for pointer in pointers:
        # A record's creation stamp is written as an ISO string by dispatch and
        # as an epoch by some fixtures and older writers, and ``parse_utc``
        # reads both -- but only from the value itself. Stringifying first turned
        # an epoch into a date-less string, so such a record dated nothing and
        # its session read live forever.
        created = parse_utc(pointer.get("created_at"))
        if created is not None:
            instants.append(created.timestamp())
    return min(instants) if instants else None


def _iso(instant: float | None) -> str | None:
    """One instant as the view carries it, or ``None`` when it is undated."""

    if instant is None:
        return None
    return datetime.fromtimestamp(instant, tz=UTC).isoformat()


def _answer(
    session: str,
    *,
    last_heard: float | None,
    now_seconds: float,
    after_hours: float,
) -> dict[str, Any]:
    """One session's answer, from the instant it was last heard."""

    threshold = after_hours * 60.0 * 60.0
    if last_heard is None:
        # Nothing dates the session at all. Absence of evidence is not evidence
        # that it is lost: there is no record of its own here to retire, and a
        # caller that met the session through its records always has one.
        return {
            "session": session or None,
            "last_heard_at": None,
            "lost": False,
            "lost_since": None,
        }
    age = max(0.0, now_seconds - last_heard)
    lost = age > threshold
    return {
        "session": session or None,
        "last_heard_at": _iso(last_heard),
        "lost": lost,
        "lost_since": _iso(last_heard + threshold) if lost else None,
    }


class LostSessionReads:
    """One pass's answers about every session it lists.

    A pass over forty pointers owned by six sessions must not cost forty
    derivations: each one reads a registration, a lease and -- when nothing has
    heard the session -- the process table. This holds the pointers the pass
    already listed, indexes them by pair, and answers each pair once. The
    process walk and the census are read once for the whole set, lazily, so a
    pass whose sessions are all heard by lease pays for no walk at all.

    The answers are kept as the dicts :func:`session_lost` returns, so a caller
    that wants to record them can hand the same object on.
    """

    def __init__(
        self,
        *,
        pointers: Iterable[Mapping[str, Any]] = (),
        now: datetime | None = None,
        after_hours: float | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        self._now = datetime.now(tz=UTC) if now is None else now
        self._after_hours = float(after_hours) if after_hours is not None else None
        self._config = config
        self._by_pair: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
        for pointer in pointers:
            if not isinstance(pointer, Mapping):
                continue
            session = str(pointer.get("session") or "")
            if not session:
                continue
            project = str(pointer.get("project") or "")
            self._by_pair.setdefault((project, session), []).append(pointer)
        self._answers: dict[tuple[str, str], dict[str, Any]] = {}
        self._live_sessions: set[str] | None = None
        self._census_pairs: set[tuple[str, str]] | None = None
        self._harness_addresses: dict[str, dict[str, Any]] | None = None

    def _reading(self, key: tuple[str, str]) -> dict[str, Any]:
        """The pair's answer, derived once. Its derivation is one named read."""

        from . import harness_sessions

        if self._harness_addresses is None:
            self._harness_addresses = harness_sessions.addresses(
                {session for _project, session in self._by_pair} | {key[1]}
            )
        known = self._harness_addresses.get(key[1], {}).get("reachable")
        if known is None and self._live_sessions is None:
            self._live_sessions = live_process_sessions(
                {session for _project, session in self._by_pair} | {key[1]}
            )
        if known is None and self._census_pairs is None:
            self._census_pairs = live_census_pairs()
        return session_lost(
            key[0],
            key[1],
            pointers=self._by_pair.get(key, ()),
            now=self._now,
            after_hours=self._after_hours,
            live_sessions=self._live_sessions,
            census_pairs=self._census_pairs,
            config=self._config,
            harness_addresses=self._harness_addresses,
        )

    def answer(self, session: str, project: str = "") -> dict[str, Any]:
        """The answer for one pair, derived once per pass.

        ``project`` decides which project's registration and lease are read; a
        row naming no project takes the pair its session owns, if it owns one,
        because a session's id is what the record names and the project only
        decides where its registration lives.
        """

        key = (project, session)
        if key in self._answers:
            return self._answers[key]
        if key not in self._by_pair and not project:
            owned = sorted(pair for pair in self._by_pair if pair[1] == session)
            if owned:
                key = owned[0]
        if key in self._answers:
            return self._answers[key]
        answer = self._reading(key)
        self._answers[key] = answer
        return answer

    def answers(self, pairs: Iterable[tuple[str, str]]) -> list[dict[str, Any]]:
        """One answer per distinct pair, in the order first asked."""

        seen: list[tuple[str, str]] = []
        for project, session in pairs:
            key = (project, session)
            if key in self._answers or key in seen:
                continue
            seen.append(key)
        return [self.answer(session, project) for project, session in seen]

    def count(self) -> int:
        """How many derivations the pass has made."""

        return len(self._answers)


def session_lost(
    project: str,
    session: str,
    *,
    pointers: Iterable[Mapping[str, Any]] = (),
    now: datetime | None = None,
    after_hours: float | None = None,
    config: Mapping[str, Any] | None = None,
    live_sessions: set[str] | None = None,
    census_pairs: set[tuple[str, str]] | None = None,
    harness_addresses: Mapping[str, Mapping[str, Any]] | None = None,
    harness_ended: bool | None = None,
) -> dict[str, Any]:
    """Whether one session is lost, with the instant it was last heard.

    ``pointers`` is the session's own live records, which a caller usually
    already holds: this adds no read of the live directory. ``live_sessions``
    and ``census_pairs`` are the process and session-host readings supplied by
    a caller asking about several sessions so one walk and one census answer
    them all; left ``None``, each is read here for this session alone.

    ``harness_ended`` carries a caller's observed harness exit without another
    harness read. A live harness is heard now and an ended one is dated by its
    oldest owned record. Unknown harnesses use the follower, census and process evidence,
    then the last lease or release stamp, then their oldest live record.
    """

    from .admission.queueing import SERVICE_SESSION

    if session == SERVICE_SESSION:
        # The admission service files requests under this name when no
        # coordinator owns the plan. No coordinator stands behind it: it
        # registers no follower and no process carries it, so the clock below
        # could only date it from its oldest record and would one day read it
        # lost, dropping every request the service exists to launch. Its work
        # is launched by the service, never answered by a session, so nothing
        # here can be lost.
        return _answer(session, last_heard=None, now_seconds=0.0, after_hours=0.0)

    records = [pointer for pointer in pointers if isinstance(pointer, Mapping)]
    moment = datetime.now(tz=UTC) if now is None else now
    now_seconds = moment.timestamp()
    from .obligations import session_usage_paused

    if session_usage_paused(session):
        return {
            **_answer(session, last_heard=None, now_seconds=now_seconds, after_hours=0),
            "classification": "paused",
        }
    threshold = (
        float(after_hours)
        if after_hours is not None
        else lost_session_after_hours(config)
    )

    attended = session_attended(
        project,
        session,
        harness_addresses=harness_addresses,
        harness_ended=harness_ended,
        live_sessions=live_sessions,
        census_pairs=census_pairs,
    )
    if attended is True:
        return _answer(
            session,
            last_heard=now_seconds,
            now_seconds=now_seconds,
            after_hours=threshold,
        )

    instants: list[float] = []
    # The shared clock dates an ended harness from its own records, excluding
    # proxy leases. An observed exit must not discard an available age.
    unattended = _unattended_seconds(
        project,
        session,
        now_seconds=now_seconds,
        pointers=records if attended is False else (),
        follower_counts=attended is not False,
    )
    if unattended is not None:
        instants.append(now_seconds - unattended)
    else:
        oldest = _oldest_record_instant(records)
        if oldest is not None:
            instants.append(oldest)

    return _answer(
        session,
        last_heard=max(instants) if instants else None,
        now_seconds=now_seconds,
        after_hours=threshold,
    )
