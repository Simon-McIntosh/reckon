"""Account for merged implementations whose sections are still implementable."""

from __future__ import annotations

import contextvars
import copy
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from reckon import _store, file_memo, ledger
from reckon._plan_html import section_record_id
from reckon._schema import parse_plan_ref
from reckon._timestamps import parse_utc
from reckon.crew.dispatch_sections import project_mount_repository
from reckon.crew.node import normalize_section
from reckon.crew.promotion_scope import _revision_is_ancestor
from reckon.evidence import EXECUTABLE_SECTION_ROLES

DECLARATION_DUTY_KIND = "section-declaration-owed"

# A coordinator records a partial delivery as a section comment through the
# ordinary plan writer. The run id scopes that judgement to this delivery, so
# another merged node in the same section still owes its own accounting.
PARTIAL_DELIVERY_COMMENT_PREFIX = "c-partial-"


def section_carries_partial_delivery(
    state: Mapping[str, Any], section: str, run_id: str
) -> bool:
    """Whether the plan records a partial delivery for this run's section.

    A coordinator records one when only part of a section landed. It names the
    run it judged, so that run's own landing must not declare the section done
    over the judgement, and the section's declaration duty is not owed for it.
    The id is derived from the run, which a writer may spell raw or with its
    punctuation replaced, so both spellings are matched. This is the one
    partial-delivery predicate: every site that decides on the record calls it
    rather than scanning the comments itself.
    """
    wanted = section_record_id(section)
    names = {
        PARTIAL_DELIVERY_COMMENT_PREFIX + run_id,
        PARTIAL_DELIVERY_COMMENT_PREFIX + re.sub(r"[^A-Za-z0-9._-]+", "-", run_id),
    }
    return any(
        isinstance(comment, Mapping)
        and str(comment.get("id") or "") in names
        and str(comment.get("body") or "").strip()
        for key, comments in (state.get("comments") or {}).items()
        if section_record_id(key) == wanted
        for comment in comments
    )


#: A watched directory's stat identity: its inode and modification time, which
#: move whenever a file is added to, removed from or renamed over in it.
DirectoryIdentity = dict[str, tuple[int, int]]

#: The directory identity one obligations sweep read for the plan tree, or
#: ``None`` when the caller is not a sweep. The cache below answers a plan from
#: its parsed state while the directory holding it reports the same identity, so
#: an unchanged sweep parses and stats no plan. A caller outside a sweep, and a
#: sweep reusing an identity it did not recompute, gets ``None`` and therefore
#: validates each plan against its own file signature.
_PLAN_DIRECTORY_IDENTITY: contextvars.ContextVar[DirectoryIdentity | None] = (
    contextvars.ContextVar("plan_directory_identity", default=None)
)


@contextmanager
def plan_directory_identity(identity: DirectoryIdentity | None) -> Iterator[None]:
    """Publish one sweep's plan-tree directory identity to the plan cache."""
    token = _PLAN_DIRECTORY_IDENTITY.set(identity)
    try:
        yield
    finally:
        _PLAN_DIRECTORY_IDENTITY.reset(token)


@dataclass
class _PlanRead:
    """One plan's parsed state and the evidence its reuse is valid under."""

    directory_identity: tuple[int, int] | None
    file_signature: tuple[int, ...] | None
    state: dict
    version: int


@dataclass
class _PlanReads:
    """The parsed plans one project's checkout has served, keyed by file path."""

    paths: dict[str, Path] = field(default_factory=dict)
    reads: dict[str, _PlanRead] = field(default_factory=dict)


#: Keyed by ``(project, checkout)``. Held for the life of the process, as the
#: producer is; a test that wants a cold read clears it.
_PLAN_READS: dict[tuple[str, str], _PlanReads] = {}


def clear_plan_reads() -> None:
    """Drop every parsed plan, so a later read parses from disk again."""
    _PLAN_READS.clear()


def plan_reads_snapshot() -> list[_PlanReads]:
    """The parsed plans this process still holds, for a census of its memory.

    The store is held for the life of the process because the sweep it serves
    would otherwise re-parse every plan on every turn, so a long-lived service
    accumulates the plan set of every project it has read. A caller sizing the
    service's resident set needs the held states themselves; a list of them is
    copied here so the census does not hold the lock its readers take.
    """
    return list(_PLAN_READS.values())


def _read_plan_reusing(project: str, plan: str, checkout: Path) -> tuple[dict, int]:
    """Read one plan's state, re-parsing it only while it has changed.

    The state a plan file yields is a pure function of its bytes, so a reader
    that has parsed it keeps the result until the file moves. A sweep tells this
    cache which directories of the plan tree moved since its last read: while
    the plan's own directory reports the same identity, the stored parse is
    returned with no stat and no parse at all. When the directory has moved --
    or when no sweep identity is available -- the plan is validated against its
    own file signature, so exactly the plan that changed is parsed again and its
    unchanged neighbours are not.

    A caller receives its own copy, so one reader changing the state it was
    given cannot reach the next reader's answer.
    """
    store = _PLAN_READS.setdefault((project, str(checkout)), _PlanReads())
    identity = _PLAN_DIRECTORY_IDENTITY.get()
    path = store.paths.get(plan)
    if path is not None and identity is not None:
        directory = str(path.parent)
        current = identity.get(directory)
        read = store.reads.get(str(path))
        if (
            current is not None
            and read is not None
            and read.directory_identity == current
        ):
            return copy.deepcopy(read.state), read.version
    if path is None:
        path = _store._resolve_html_file(project, plan, checkout, "plan")
        if path is None:
            store.reads.pop(plan, None)
            return _store.read_plan(project, plan, checkout)
        store.paths[plan] = path
    key = str(path)
    directory = str(path.parent)
    try:
        signature: tuple[int, ...] | None = file_memo.file_signature(path)
    except OSError:
        # The file the last read settled has gone or been renamed: resolve again
        # rather than serving a parse of bytes that are no longer there.
        store.paths.pop(plan, None)
        store.reads.pop(key, None)
        resolved = _store._resolve_html_file(project, plan, checkout, "plan")
        state, version = _store.read_plan(project, plan, checkout)
        if resolved is not None:
            store.paths[plan] = resolved
            try:
                settled = file_memo.file_signature(resolved)
            except OSError:
                settled = None
            store.reads[str(resolved)] = _PlanRead(
                directory_identity=(identity or {}).get(str(resolved.parent)),
                file_signature=settled,
                state=copy.deepcopy(state),
                version=version,
            )
        return state, version
    read = store.reads.get(key)
    if read is not None and read.file_signature == signature:
        read.directory_identity = (identity or {}).get(directory)
        return copy.deepcopy(read.state), read.version
    state, version = _store.read_plan(project, plan, checkout)
    store.reads[key] = _PlanRead(
        directory_identity=(identity or {}).get(directory),
        file_signature=signature,
        state=copy.deepcopy(state),
        version=version,
    )
    return state, version


def merged_section_items_by_session(
    project: str,
    pointers: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    session: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """One duty per merged, unaccounted section owned by this session.

    A declaration remains the release authority. Reachability supplies evidence
    for the duty, never permission to advance the declaration or its waiters.
    Plan reads and reachability answers are shared across this derivation.
    """
    checkout = project_mount_repository(project)
    if checkout is None:
        return {}
    from reckon.crew import obligations as obligations_module

    rows = obligations_module.recorded_run_rows(project, checkout)
    if rows is None:
        # The pass has not read this project in this process, so the session's
        # own slice comes from the writers' projection rather than the whole
        # ledger. The filter below still applies to it unchanged.
        rows = ledger.session_rows(project, session, checkout)
    candidates = {
        str(record.get("run_id") or ""): record
        for record in [*pointers, *rows]
        if record.get("session") and (session is None or record["session"] == session)
    }
    plans: dict[str, tuple[dict, int]] = {}
    reachable: dict[str, bool] = {}
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for run_id, record in candidates.items():
        node = record.get("node")
        node = node if isinstance(node, Mapping) else {}
        role = str(node.get("role") or record.get("role") or "implement")
        plan = str(node.get("plan") or record.get("plan") or "")
        section = section_record_id(node.get("section") or record.get("section"))
        revision = str(record.get("promoted_revision") or "").strip()
        if not (run_id and plan and section and revision):
            continue
        if role not in EXECUTABLE_SECTION_ROLES:
            continue
        if plan not in plans:
            plans[plan] = _read_plan_reusing(project, plan, checkout)
        state, _version = plans[plan]
        declaration = next(
            (
                value
                for key, value in (state.get("section_declarations") or {}).items()
                if section_record_id(key) == section
            ),
            None,
        )
        if declaration != "implementable":
            continue
        if section_carries_partial_delivery(state, section, run_id):
            continue
        if revision not in reachable:
            reachable[revision] = _revision_is_ancestor(checkout, revision, "HEAD")
        if reachable[revision]:
            groups[str(record["session"]), plan, section].append(
                {
                    **record,
                    "run_id": run_id,
                    "head": revision,
                    "node": str(node.get("id") or record.get("node") or ""),
                }
            )

    waiters: dict[tuple[str, str], set[str]] = defaultdict(set)
    for pointer in pointers:
        if pointer.get("phase") not in {"awaiting-upstream", "blocked-upstream"}:
            continue
        for ref in pointer.get("waits") or ():
            parsed = parse_plan_ref(str(ref))
            if parsed and parsed.stage and (parsed.project or project) == project:
                key = (parsed.slug, section_record_id(parsed.stage))
                waiters[key].add(str(pointer.get("run_id") or ""))

    items: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (owner, plan, section), merged in sorted(groups.items()):
        record = merged[-1]
        run_id = record["run_id"]
        waiting = sorted(waiters[plan, section] - {""})
        state, version = plans[plan]
        declaration_key = next(
            key
            for key in state["section_declarations"]
            if section_record_id(key) == section
        )
        done_ops = [
            {
                "op": "set",
                "path": f"section_declarations.{declaration_key}",
                "value": "done",
            }
        ]
        partial_ops = [
            {
                "op": "append",
                "target": "comments",
                "section": section,
                "item": {
                    "id": PARTIAL_DELIVERY_COMMENT_PREFIX + row["run_id"],
                    "who": owner,
                    "when": now.isoformat(),
                    "body": f"Run {row['run_id']} delivered only part of this section; remaining work stays implementable.",
                },
            }
            for row in merged
        ]
        command_prefix = f"edit_plan(project={project!r}, slug={plan!r}, expected_version={version}, "
        completed = parse_utc(record.get("completed_at"))
        items[owner].append(
            {
                "kind": DECLARATION_DUTY_KIND,
                "run_id": run_id,
                "node": str(record.get("node") or ""),
                "plan": plan,
                "section": section,
                "head": record["head"],
                "merged_run_ids": [row["run_id"] for row in merged],
                "waiting_requests": waiting,
                "held_count": len(waiting),
                "age_seconds": max(0, int((now - completed).total_seconds()))
                if completed
                else 0,
                "reason": (
                    f"Merged run(s) {', '.join(row['run_id'] for row in merged)} reached "
                    f"the primary checkout while {plan}#{section} remains implementable; "
                    f"waiting requests: {', '.join(waiting) or 'none'}. Record the "
                    "section done or deferred, or record a partial delivery for the named runs."
                ),
                "next_command": f"/reckon-edit {plan} {normalize_section(section)}",
                "next_action_form": command_prefix + f"ops={done_ops!r})",
                "partial_action_form": command_prefix + f"ops={partial_ops!r})",
            }
        )
    return items


def merged_section_items(
    project: str,
    session: str,
    pointers: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
) -> list[dict[str, Any]]:
    """One session's slice of the shared section-accounting derivation."""
    return merged_section_items_by_session(
        project, pointers, now=now, session=session
    ).get(session, [])
