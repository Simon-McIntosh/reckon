"""What could release a request held on its upstream waits.

A request stored ``awaiting-upstream`` is not one condition. Its upstream may be
being built right now; it may be nobody's work at all; or it may name a section
that can never land, because the plan carrying it is gone or closed. The three
read differently to the session that owns the request: the first needs nothing,
the second is a prompt to the owner after a threshold, and the third is work
already lost and is retired on the pass that finds it.

The class is derived here from the same per-ref state the admission pass already
resolves, so a wait is never judged twice.

The module writes exactly one thing: the single watch-stream row a beginning
condition announces (:func:`announce_unbuilt_wait`). Every other reading here is
store-and-plan work that returns a value to its caller.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reckon import flight

#: The request's upstream is being built or queued, so nothing is owed.
PROGRESSING = "progressing"

#: Every unlanded upstream is still open and nothing is building it.
IDLE = "idle"

#: An upstream names something that can never land, so the wait cannot resolve.
STRANDED = "stranded"

WAIT_CLASSES: tuple[str, ...] = (PROGRESSING, IDLE, STRANDED)

#: How long an idle wait may stand before its owner is told once.
DEFAULT_REPORT_AFTER_HOURS = 72.0

#: The flight block and slot that carry the idle report threshold.
REPORT_AFTER_HOURS_KEY = "stranded_wait"
REPORT_AFTER_HOURS_SLOT = "report_after_hours"

#: The duty recorded when a request waits on sections nobody has taken.
WAIT_UNBUILT_DUTY_KIND = "wait-unbuilt"

#: The watch-stream row announcing such a wait when it starts.
WAIT_UNBUILT_EVENT = "wait-unbuilt"


def report_after_hours(config: Mapping[str, Any] | None = None) -> float:
    """The configured idle-report threshold in hours, or the shipped default.

    Zero is honoured: an operator who sets it means that any idle wait is
    reported on the pass that finds it. Only a figure the schema cannot hold -- a
    boolean, a non-number, or a negative -- falls back to the shipped default,
    because such a value is a broken layer rather than a threshold.
    """
    resolved: Mapping[str, Any]
    if config is not None:
        resolved = config
    else:
        try:
            resolved = flight.resolve().config
        except Exception:  # noqa: BLE001 - an unreadable flight layer is the default
            resolved = {}
    block = resolved.get(REPORT_AFTER_HOURS_KEY)
    value = block.get(REPORT_AFTER_HOURS_SLOT) if isinstance(block, Mapping) else None
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return DEFAULT_REPORT_AFTER_HOURS
    return float(value)


def classify(
    *,
    stranded: Sequence[str],
    working: Sequence[str],
    unlanded: Sequence[str],
) -> tuple[str, str]:
    """The class one waiting request carries, and the account a reader shows.

    ``stranded`` names the upstreams that can never land, ``working`` the runs
    still on their way to landing an upstream, and ``unlanded`` the upstream
    sections that have not landed yet. A stranded upstream outranks the others:
    one that cannot land will not be released by anything still working.
    """
    if stranded:
        return STRANDED, "cannot land: " + "; ".join(stranded)
    if working:
        return PROGRESSING, ""
    if unlanded:
        return IDLE, "nobody is building " + ", ".join(unlanded)
    return PROGRESSING, ""


def section_cannot_land(
    ref: str,
    *,
    project: str,
    docs_dir: Path | None,
    inventory: Mapping[str, Mapping[str, Any]],
) -> str:
    """Why one section ref can never land, or the empty string when it can.

    Three facts make a section unreachable: its plan document is absent, the
    plan is closed, superseded or abandoned with the section not done, or the
    plan carries no such section. An unreadable plan is none of them -- a plan
    whose document exists but does not parse is withheld, because retiring work
    on the strength of a failed read would discard a request a working read
    would have released.
    """
    from reckon._schema import parse_plan_ref
    from reckon.lifecycle import TERMINAL_STATUSES

    from .admission import wait_refs as _wait_refs

    if docs_dir is None:
        return ""
    parsed = parse_plan_ref(str(ref))
    if parsed is None or not parsed.stage:
        return ""
    target_project = parsed.project or project
    target_docs = _wait_refs._docs_for_project(
        target_project, current_project=project, current_docs=docs_dir
    )
    if target_docs is None:
        return f"{ref}: project {target_project!r} is not mounted"
    slug = parsed.slug
    section = parsed.stage
    item = inventory.get(slug)
    if item is None:
        if not (Path(target_docs) / "plans" / f"{slug}.html").is_file():
            return f"{ref}: plan {slug!r} does not exist"
        return ""
    if str(_wait_refs._section_status(item, section)).lower() == "done":
        return ""
    status = str(item.get("workflow_status") or item.get("status") or "")
    if status in TERMINAL_STATUSES:
        return f"{ref}: plan {slug!r} is {status} and {slug}#{section} is not done"
    declarations = item.get("section_declarations") or {}
    known = {str(key) for key in declarations}
    if known and section not in known:
        return f"{ref}: plan {slug!r} carries no section {section!r}"
    return ""


def section_key(ref: str, project: str) -> tuple[str, str, str] | None:
    """The ``(project, plan, section)`` a section wait names.

    This is the one owner of the section-ref grammar: the admission pass's
    release trigger (:mod:`reckon.crew.admission.release`) and every reader
    here call it, so the ref spelling is decided in one place and cannot drift
    between the route that releases a waiter and the view that reports it.

    ``None`` for every other kind of ref: a ``run:``, ``gate:`` or
    ``readiness:`` wait is a different promise and has its own reader, so a
    caller asking which sections a request waits on asks exactly the ones the
    admission pass resolves as sections.
    """
    from reckon._schema import parse_plan_ref

    from .admission.shared import (
        GATE_REF_PREFIX,
        READINESS_REF_PREFIX,
        REQUEST_REF_PREFIX,
        normalize_section,
    )

    text = str(ref)
    if text.startswith((GATE_REF_PREFIX, REQUEST_REF_PREFIX, READINESS_REF_PREFIX)):
        return None
    plan_ref, separator, section = text.partition("#")
    if not separator or not section or "#" in section or "@" in section:
        return None
    parsed = parse_plan_ref(plan_ref)
    if parsed is None or parsed.stage or parsed.followup:
        return None
    return parsed.project or project, parsed.slug, normalize_section(section)


def _section_requested(
    key: tuple[str, str, str], live: Sequence[Mapping[str, Any]]
) -> bool:
    """Whether any live request already works the section one wait names."""
    from .admission.shared import normalize_section

    target_project, plan, section = key
    for pointer in live:
        node = pointer.get("node") or {}
        if str(node.get("plan") or pointer.get("plan") or "") != plan:
            continue
        named = normalize_section(
            str(node.get("section") or pointer.get("section") or "")
        )
        if named != section:
            continue
        owner = str(pointer.get("project") or "")
        if owner and owner != target_project:
            continue
        return True
    return False


def sections_still_unbuilt(
    refs: Sequence[str],
    *,
    project: str,
    live: Sequence[Mapping[str, Any]],
) -> list[str]:
    """The section waits no live request has taken, read from the store alone.

    This is the half of the reading a view can take without opening a plan: a
    request that is live is somebody's work whatever the plan says, and one
    that has gone has either landed or been retired. The landed half needs the
    plan and is taken where that read is already owed, so a caller with only
    the live set reports a section that has landed until the next pass
    re-reads it.
    """
    unbuilt: list[str] = []
    for ref in refs:
        key = section_key(ref, project)
        if key is None or _section_requested(key, live):
            continue
        unbuilt.append(str(ref))
    return unbuilt


def unbuilt_sections(
    pointer: Mapping[str, Any],
    *,
    live: Sequence[Mapping[str, Any]],
    cache: dict[str, Any] | None = None,
) -> list[str]:
    """The section waits a request names that are neither landed nor anybody's.

    A wait on such a section is work nobody will start: the request cannot move
    until something takes it, so its owner is the only party who can release it.
    A section that has landed is excluded because the wait it names is over, and
    a section a live request already works is excluded because that request's
    own record is where the work is tracked.

    A section whose plan cannot be read is excluded rather than reported: an
    unreadable plan is no evidence that the work is untaken, and a record that
    cannot name a section cannot be acted on. The class derivation reads the
    same plan cache this does, so a pass asking both pays for one read.
    """
    from .admission import readiness as _readiness
    from .admission import wait_refs as _wait_refs

    refs = _wait_refs.section_waits_for(pointer)
    project = str(pointer.get("project") or "")
    repo_root = str(pointer.get("repo") or "")
    docs_dir = Path(repo_root) / "docs" if repo_root else None
    pending = sections_still_unbuilt(refs, project=project, live=live)
    if not pending or docs_dir is None:
        return []
    shared = cache if cache is not None else {}
    # One plan read per plan, however many of its sections the request waits
    # on: the read is cached against the plan's own file identities, and a
    # per-ref call would walk it once for each.
    by_plan: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for ref in pending:
        key = section_key(ref, project)
        if key is None:
            continue
        parsed_project, slug, section = key
        by_plan.setdefault((parsed_project, slug), []).append((str(ref), section))
    unbuilt: list[str] = []
    for (target_project, slug), members in by_plan.items():
        target_docs = _wait_refs._docs_for_project(
            target_project, current_project=project, current_docs=docs_dir
        )
        if target_docs is None:
            continue
        try:
            _rows, inventory = _readiness._readiness_rows(
                target_project,
                target_docs,
                shared,
                slug,
                tuple(ref for ref, _section in members),
                inventory_only=True,
            )
        except Exception:  # noqa: BLE001, S112 - an unreadable plan names no work
            continue
        item = inventory.get(slug)
        if item is None:
            continue
        for ref, section in members:
            if str(_wait_refs._section_status(item, section)).lower() == "done":
                continue
            unbuilt.append(ref)
    return unbuilt


def unbuilt_row(pointer: Mapping[str, Any], sections: Sequence[str]) -> dict[str, Any]:
    """One watch-stream row announcing a wait whose upstream nobody has taken.

    The row is addressed to the request's own session, so a pane scoped to
    another session never reads it. It states the sections by plan and section,
    because the owner's next act is to queue exactly those and an answer that
    named only the plans would leave the owner reading the plan to find them.
    """
    node = pointer.get("node")
    node = node if isinstance(node, Mapping) else {}
    run_id = str(pointer.get("run_id") or "")
    project = str(pointer.get("project") or "")
    session = str(pointer.get("session") or "")
    plan = str(node.get("plan") or pointer.get("plan") or "")
    section = str(node.get("section") or pointer.get("section") or "")
    named = ", ".join(str(ref) for ref in sections)
    return {
        "project": project,
        "event": WAIT_UNBUILT_EVENT,
        "kind": WAIT_UNBUILT_EVENT,
        "observed_at": datetime.now(tz=UTC).isoformat(),
        "run_id": run_id,
        "node": str(node.get("id") or ""),
        "session": session,
        "plan": plan,
        "section": section,
        "sections": [str(ref) for ref in sections],
        "detail": (
            f"the request for {plan} §{section} waits on work nobody has taken: "
            f"{named}; queue it or drop the request"
        ),
    }


def announce_unbuilt_wait(pointer: Mapping[str, Any], sections: Sequence[str]) -> None:
    """Append the row for a wait whose upstream nobody has taken.

    Called by the admission pass on the change that starts the condition, so a
    condition that holds draws one row rather than one per pass. A stream that
    cannot be written costs the announcement and nothing else: the wait is
    already stored and the next pass that clears it is unaffected.
    """
    from reckon.crew import runs
    from reckon.crew.run_paths import watch_stream_path

    try:
        row = unbuilt_row(pointer, sections)
        if not row["project"] or not row["run_id"] or not row["session"]:
            return
        runs._append_watch_lines(watch_stream_path(row["project"]), [row])
    except Exception:  # noqa: BLE001 - a row that cannot be written blocks no wait
        return
