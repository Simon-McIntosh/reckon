"""Plan sections a coordinator has taken out of the automatic fill.

Dropping a waiting request and stopping a launched run are both a coordinator's
decision that a plan section must not be worked on again until they say
otherwise. The fill re-reads a plan whenever the plan file moves, so a removal
kept nowhere but in the absence of a request is undone by the next edit to the
plan: the section is filed again minutes later under a session that never asked
for it.

One record per project holds those decisions, keyed by plan and section, and
carries the kind of removal, the reason given, the session that made it and
when. The fill reads it before filing a section; an explicit dispatch of the
section and an operator's release both remove it. The plan file itself is never
edited by a removal, and the section's declaration stays as written.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: A request withdrawn before it launched.
KIND_DROP = "drop"
#: A run that had begun the section and was ended.
KIND_STOP = "stop"
KINDS = (KIND_DROP, KIND_STOP)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _normalized_section(section: Any) -> str:
    from reckon.ledger import normalize_section

    return normalize_section(str(section or ""))


def removal_path(project: str) -> Path:
    """The file one project's removals are recorded in.

    A removal is steering state rather than a request, so it lives beside the
    live pointers under the crew home and is never committed. One file per
    project keeps two removals of one plan from rewriting each other and gives
    the fill one stat to decide whether anything is removed at all.
    """
    from reckon.crew.run_paths import crew_home

    readable = re.sub(r"[^A-Za-z0-9._-]", "-", project).strip("-") or "project"
    digest = hashlib.sha256(project.encode()).hexdigest()[:12]
    return crew_home() / "removals" / f"{readable}-{digest}.json"


def _records(project: str) -> dict[str, dict[str, dict[str, Any]]]:
    """Removal and release records, keyed by plan then by section.

    An unreadable file answers no removals rather than an error: the file is
    written atomically, so a reader that cannot parse it is looking at
    something nobody wrote, and keeping work out of the queue on that basis
    would hold a section for a reason no coordinator gave.
    """
    path = removal_path(project)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    answer: dict[str, dict[str, dict[str, Any]]] = {}
    for plan, sections in loaded.items():
        if not isinstance(sections, dict):
            continue
        answer[str(plan)] = {
            str(section): record
            for section, record in sections.items()
            if isinstance(record, dict)
        }
    return answer


def _public_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Removal provenance without private retry and refill identities."""
    return {
        key: value
        for key, value in record.items()
        if key not in {"change_id", "request_id"}
    }


def removals(project: str) -> dict[str, dict[str, dict[str, Any]]]:
    """Active removals, excluding permissions to file a released section."""
    return {
        plan: {
            section: _public_record(record)
            for section, record in sections.items()
            if not record.get("released_at")
        }
        for plan, sections in _records(project).items()
    }


def refill_identities(project: str) -> dict[str, tuple[tuple[str, str, str, str], ...]]:
    """The per-plan removal decisions a fill must notice, including releases."""
    return {
        plan: tuple(
            (
                section,
                record.get("removed_at", ""),
                record.get("released_at", ""),
                record.get("change_id", ""),
            )
            for section, record in sorted(sections.items())
        )
        for plan, sections in _records(project).items()
    }


def release_for(project: str, plan: str, section: Any) -> dict[str, Any] | None:
    """The permission to file a released section once, if it has not been used."""
    entry = (_records(project).get(plan) or {}).get(_normalized_section(section))
    return _public_record(entry) if entry and entry.get("released_at") else None


def consume_release(project: str, plan: str, section: Any) -> None:
    """A stored request has used the permission its release granted."""
    from reckon.node_exclusive_lock import exclusive_lock

    path = removal_path(project)
    with exclusive_lock(path.with_suffix(".lock")):
        records = _records(project)
        sections = records.get(plan) or {}
        identity = _normalized_section(section)
        if not (sections.get(identity) or {}).get("released_at"):
            return
        sections.pop(identity)
        if not sections:
            records.pop(plan, None)
        _write(project, records)


def plan_removals(project: str, plan: str) -> dict[str, dict[str, Any]]:
    return dict(removals(project).get(str(plan)) or {})


def removal_for(project: str, plan: str, section: Any) -> dict[str, Any] | None:
    """The removal covering one plan section, or ``None`` when none does."""
    return plan_removals(project, plan).get(_normalized_section(section))


def _write(project: str, records: Mapping[str, Any]) -> None:
    from reckon._store import write_atomically

    path = removal_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(dict(records), sort_keys=True, indent=2) + "\n"
    write_atomically(path, lambda handle: handle.write(text))


def record(
    project: str,
    plan: str,
    section: Any,
    *,
    kind: str,
    reason: str = "",
    session: str = "",
    at: str = "",
    request_id: str = "",
) -> dict[str, Any] | None:
    """Keep one plan section out of the automatic fill.

    No record is written when the project, plan or section is unknown: the
    fill can only honour a removal it can match, and a record with an empty
    key would hold nothing while reading as though it held something.
    """
    from reckon.node_exclusive_lock import exclusive_lock

    project = str(project or "")
    plan = str(plan or "")
    section = _normalized_section(section)
    if not project or not plan or not section:
        return None
    entry = {
        "project": project,
        "plan": plan,
        "section": section,
        "kind": kind if kind in KINDS else KIND_DROP,
        "reason": str(reason or ""),
        "session": str(session or ""),
        "removed_at": at or _now(),
        "change_id": uuid.uuid4().hex,
        "request_id": request_id,
    }
    path = removal_path(project)
    with exclusive_lock(path.with_suffix(".lock")):
        records = _records(project)
        previous = (records.get(plan) or {}).get(section)
        if (
            request_id
            and previous
            and not previous.get("released_at")
            and previous.get("request_id") == request_id
            and all(
                previous.get(key) == entry[key] for key in ("kind", "reason", "session")
            )
        ):
            return _public_record(previous)
        records.setdefault(plan, {})[section] = dict(entry)
        _write(project, records)
    return _public_record(entry)


def record_for_request(
    request: Mapping[str, Any],
    *,
    kind: str,
    reason: str = "",
    session: str | None = None,
    at: str = "",
) -> dict[str, Any] | None:
    """Record a removal for the plan section a request or run names.

    The plan and section are read the same way the queue readers read them: a
    dispatched run keeps its plan in the flat field, in the node, or in the
    dispatch options, depending on the launch path, so all three are asked.
    """
    node = request.get("node")
    node = node if isinstance(node, Mapping) else {}
    plan = (
        str(request.get("plan") or "").strip()
        or str(node.get("plan") or "").strip()
        or str((request.get("dispatch_options") or {}).get("plan_slug") or "").strip()
    )
    section = node.get("section") or request.get("section")
    if session is None:
        from reckon.crew.dispatch_accounting import _coordinator_runtime

        session = _coordinator_runtime()[1] or ""
    return record(
        str(request.get("project") or ""),
        plan,
        section,
        kind=kind,
        reason=reason,
        session=session,
        at=at,
        request_id=str(request.get("run_id") or ""),
    )


def release(
    project: str, plan: str, section: Any, *, reason: str = ""
) -> dict[str, Any] | None:
    """Remove one section's removal, returning the record it removed.

    ``None`` means the section was not removed, which a caller reports rather
    than treating as a release.
    """
    from reckon.node_exclusive_lock import exclusive_lock

    plan = str(plan or "")
    section = _normalized_section(section)
    if not project or not plan or not section:
        return None
    path = removal_path(project)
    with exclusive_lock(path.with_suffix(".lock")):
        records = _records(project)
        sections = records.get(plan) or {}
        removed = sections.get(section)
        if removed is None or removed.get("released_at"):
            return None
        released = {
            **removed,
            "released_at": _now(),
            "release_reason": reason,
            "change_id": uuid.uuid4().hex,
        }
        sections[section] = released
        records[plan] = sections
        _write(project, records)
    return _public_record(released)
