"""Order queued dispatches by roadmap priority, ageing, and lane occupancy."""

from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reckon._timestamps import parse_utc
from reckon.crew.node import _TERMINAL_RUN_PHASES
from reckon.roadmap_ranking import leading_signal, section_ranking_key

STARVATION_AGE_SECONDS = 30 * 60
_LOGGER = logging.getLogger(__name__)
_PRIORITY_KEYS: dict[
    tuple[str, str], tuple[tuple[Any, ...], dict[str, tuple[Any, ...]]]
] = {}


def _named_plan_signature(docs_dir: Path, slugs: set[str]) -> tuple[Any, ...]:
    """The named plans' file identities, including absent files."""
    from reckon import file_memo

    signature: list[tuple[str, tuple[int, int, int, int, int] | None]] = []
    for slug in sorted(slugs):
        try:
            stat = (docs_dir / "plans" / f"{slug}.html").stat()
            identity = file_memo.signature_from_stat(stat)
        except OSError:
            identity = None
        signature.append((slug, identity))
    return tuple(signature)


def _plan_priority_state(docs_dir: Path, slug: str, project: str) -> str | None:
    """The named plan's structured ranking inputs, without editorial stamps."""
    from reckon import _plan_html
    from reckon.crew.plan_review import _plan_inventory_item
    from reckon.roadmap import _decision_rows

    item = _plan_inventory_item(project, docs_dir, slug)
    if item is None:
        return None
    priority = {
        field: item.get(field)
        for field in (
            "type",
            "status",
            "archived",
            "sprint",
            "roi",
            "effort",
            "effort_hours",
            "wall_clock_hours",
            "effort_calibrated",
            "impl",
            "depends_on",
            "after",
            "blocks",
            "blockers",
            "section_declarations",
            "section_depends_on",
            "decision_sections",
        )
    }
    priority["followups"] = sorted(
        (str(row.get("id") or ""), str(row.get("status") or "open"))
        for row in item.get("followups") or []
    )
    priority["decisions"] = sorted(
        (row["id"], row["status"], sorted(row.get("sections") or []))
        for row in _decision_rows(item, item.get("decision_sections"))
    )
    # Gate text can declare section waits, so the ref reader's text inputs stay.
    priority["gates"] = [
        {
            field: gate.get(field)
            for field in (
                "id",
                "section",
                "gated_sections",
                "status",
                "verdict",
                "passed",
                "transition",
                "gating_plan",
                "decision",
                "measure",
                "required_evidence",
                "evidence",
            )
        }
        for gate in item.get("gates") or []
    ]
    state, text = _plan_html.read_state_and_text_file(
        docs_dir / "plans" / f"{slug}.html"
    )
    priority["sections"] = [
        {field: record.get(field) for field in ("id", "status", "effort_hours")}
        for record in state.get("sections") or []
    ]
    priority["section_ids"] = [
        identity for identity, _heading in _plan_html.authored_section_headings(text)
    ]
    return json.dumps(priority, sort_keys=True, separators=(",", ":"))


def _roadmap_input_signature(
    docs_dir: Path, slugs: set[str], project: str
) -> tuple[Any, ...]:
    """Queued plans' priority state and the sprint inputs used beside them.

    File identities avoid reparsing unchanged plans, but only their structured
    priority state enters the roadmap key. An unrelated plan or an editorial
    change therefore leaves the queued work's priorities reusable.
    """
    from reckon import file_memo
    from reckon._store import state_path

    plans = tuple(
        (
            slug,
            file_memo.memoized_key(
                "queue_plan_priority",
                (project, str(docs_dir), slug, identity),
                lambda slug=slug: _plan_priority_state(docs_dir, slug, project),
            )
            if identity is not None
            else None,
        )
        for slug, identity in _named_plan_signature(docs_dir, slugs)
    )
    signature: list[tuple[str, tuple[int, int, int, int, int] | None]] = []
    paths = {
        state_path(project, "index"),
        state_path(project, "index", root=docs_dir.parent),
    }
    directory = docs_dir / "sprints"
    try:
        identity = file_memo.file_signature(directory)
    except OSError:
        identity = None
    files = file_memo.memoized_key(
        "queue_priority_directory",
        (str(directory), identity),
        lambda: tuple(directory.glob("*.html")),
    )
    paths.update(files)
    for path in sorted(paths):
        try:
            identity = file_memo.file_signature(path)
        except OSError:
            identity = None
        signature.append((str(path), identity))
    return plans, tuple(signature)


def _roadmap_priority_keys(
    queued_pointers: Sequence[Mapping[str, Any]],
) -> dict[int, tuple[Any, ...]]:
    """Resolve section signals from queued plans, without project discovery."""
    from reckon.crew.plan_review import _plan_inventory_item
    from reckon.mcp_discovery import _docs_dir_for_project
    from reckon.roadmap import build_roadmap, roadmap_build_scope

    keys: dict[int, tuple[Any, ...]] = {}
    projects = {
        str(row.get("project") or "")
        for row in queued_pointers
        if row.get("project") and row.get("plan") and row.get("section")
    }
    for project in projects:
        try:
            docs_dir = _docs_dir_for_project(project, None)
            cache_key = (project, str(docs_dir.resolve())) if docs_dir else None
            slugs = {
                str(pointer.get("plan") or "")
                for pointer in queued_pointers
                if str(pointer.get("project") or "") == project and pointer.get("plan")
            }
            signature = (
                _roadmap_input_signature(docs_dir, slugs, project) if docs_dir else ()
            )
            cached = _PRIORITY_KEYS.get(cache_key) if cache_key else None
            if cached is not None and cached[0] == signature:
                project_keys = cached[1]
            else:
                inventory = (
                    [
                        item
                        for slug in sorted(slugs)
                        if (item := _plan_inventory_item(project, docs_dir, slug))
                        is not None
                    ]
                    if docs_dir
                    else []
                )
                with roadmap_build_scope(
                    resolve_coordinators=False,
                    classify_runs=False,
                    audit_landings=False,
                ):
                    report = build_roadmap(
                        project,
                        inventory,
                        [],
                        docs_dir=docs_dir,
                        include_attempts=False,
                    )
                sprint_order = {
                    str(row["ref"]): int(row["order"]) - 1
                    for row in report.get("sprints") or ()
                    if row.get("ref") and row.get("order")
                }
                critical = set(report.get("critical_path", {}).get("sections") or ())
                project_keys = {
                    str(row["ref"]): section_ranking_key(
                        row, critical_sections=critical, sprint_order=sprint_order
                    )
                    for row in report.get("immediate_roadmap") or ()
                    if row.get("ref")
                }
                if cache_key is not None:
                    _PRIORITY_KEYS[cache_key] = (signature, project_keys)
        except Exception as exc:  # noqa: BLE001 - an unreadable roadmap yields no invented key
            _LOGGER.debug("roadmap priority unavailable for %s: %s", project, exc)
            continue
        for pointer in queued_pointers:
            if str(pointer.get("project") or "") != project:
                continue
            ref = f"{pointer.get('plan')}#{pointer.get('section')}"
            key = project_keys.get(ref)
            if key is not None:
                keys[id(pointer)] = key
    return keys


def _priority(pointer: Mapping[str, Any]) -> int:
    """The points a request carries, zero when it carries none."""
    return _override(pointer) or 0


def _override(pointer: Mapping[str, Any]) -> int | None:
    """The points a request carries, or None when it carries none.

    ``priority`` is the field a submission and ``crew queue reprioritise`` both
    write. ``priority_override`` is read beside it because a request stored
    before the priority field existed carries only the override, and the two
    name one figure: the points this request spends from its session's budget.

    This is the only reader of those fields, so every surface that ranks or
    hoists a request follows one definition of what a priority is, and a test
    that patches this name moves all of them together.
    """
    for key in ("priority", "priority_override"):
        value = pointer.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return int(value)
    return None


def priority_reason(pointer: Mapping[str, Any]) -> str:
    """The reason string a placed request reports for its points.

    A request reprioritised after it was stored carries the override field, and
    the reason says so; a request submitted with points carries only the
    submission's own field and reports those points plainly.
    """
    points = _priority(pointer)
    if "priority_override" in pointer:
        return f"priority override {points}"
    return f"priority {points}"


def partition_placeable(
    queued_pointers: Sequence[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    """Split queued pointers into those the order can place and those it cannot.

    A request is placed by when it arrived, so one carrying no readable
    ``queued_at`` has no place in the order. One malformed record must cost its
    own place and no other request's, so every reader of the queue takes this
    split from here rather than reading the field again.
    """
    placeable: list[Mapping[str, Any]] = []
    unplaceable: list[Mapping[str, Any]] = []
    for pointer in queued_pointers:
        if parse_utc(pointer.get("queued_at")) is None:
            unplaceable.append(pointer)
        else:
            placeable.append(pointer)
    return placeable, unplaceable


def readable_queued_at(record: Mapping[str, Any], *, now: datetime) -> str:
    """The record's own arrival stamp, or a fresh one when it cannot be read.

    Every queued pointer is ordered by its ``queued_at``, so a pointer written
    without a readable one has no place until something rewrites it. A writer
    that carries a stored stamp forward keeps it when it still reads; a re-queue
    of a record whose stamp is missing or malformed stamps the moment the
    request re-enters the queue, which is when it did arrive, rather than
    writing a pointer the ordering cannot place.
    """
    stamp = record.get("queued_at")
    if parse_utc(stamp) is not None:
        return str(stamp)
    return now.astimezone(UTC).isoformat()


def exclude_waiting_from_age(
    record: dict[str, Any],
    *,
    released_at: datetime,
    since: datetime | None = None,
) -> None:
    """Move a released request's arrival stamp past the span it spent waiting.

    Ageing reads ``queued_at`` and is meant to count only the time a request
    could have launched. A request held ``awaiting-upstream`` — on a section, or
    on a readiness gate or decision of its own plan — is not launchable, so on
    release the stamp would read as that whole span of starvation and the
    request would be ordered above every priority override the moment it became
    runnable. The wait's start is ``waiting_since``, stamped when a request
    enters the waiting phase and left alone by the wait re-derivation, with
    ``waits_at`` as the fallback for a pointer written before that field
    existed; the span it held is added to ``queued_at``, so the span the order
    ranks by is time the request could actually launch.

    ``since`` names the span's start when the caller records it elsewhere — a
    plan-review hold records its start on the hold rather than on the pointer —
    so every release path excludes a span the same way instead of repeating the
    arithmetic.

    A record missing either stamp is left as it stands: without a start there is
    no span to exclude, and the arrival it already carries is the best reading.
    """
    waited_since = since or parse_utc(record.get("waiting_since"))
    if waited_since is None:
        # A request filed before ``waiting_since`` existed carries only
        # ``waits_at``, which every move between waiting phases rewrites, so it
        # can name the last move rather than the wait's start. Such a request
        # was dispatched straight into the waiting phase, so its creation is
        # the earliest the wait can have begun.
        starts = [
            stamp
            for stamp in (
                parse_utc(record.get("waits_at")),
                parse_utc(record.get("created_at")),
            )
            if stamp is not None
        ]
        waited_since = min(starts) if starts else None
    queued_at = parse_utc(record.get("queued_at"))
    if waited_since is None or queued_at is None:
        return
    held = released_at - waited_since
    if held.total_seconds() <= 0:
        return
    record["queued_at"] = min(queued_at + held, released_at).isoformat()


def _starved(queued_at: datetime | None, now: datetime) -> bool:
    return (
        queued_at is not None
        and (now - queued_at).total_seconds() >= STARVATION_AGE_SECONDS
    )


def _critical_level(
    pointer: Mapping[str, Any],
    config_for: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None,
) -> int:
    """The project's critical level, read through its resolved flight config.

    A request whose override reaches this figure is critical work and takes a
    freed slot ahead of a waiting review. Each project retunes the level in its
    own flight layer, so it is resolved per request; without a resolver the
    shipped default applies.
    """
    from reckon import flight

    config = config_for(pointer) if config_for is not None else None
    return flight.queue_critical_priority(config)


def _critical_ahead_of_reviews(
    rows: Sequence[tuple[Mapping[str, Any], str]],
    *,
    now: datetime | None,
    config_for: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None,
    is_review: Callable[[Mapping[str, Any]], bool],
    stamp: Callable[[Mapping[str, Any]], datetime | None],
) -> list[tuple[Mapping[str, Any], str]]:
    """Offer a critical request the slot ahead of a waiting delivered review.

    This is the one move the critical level makes over the shared order: a
    request at or above its project's critical level is served before the
    waiting reviews, and every other request keeps the place the urgency
    classes gave it. Two boundaries keep the rest of the order exact:

    * An aged request keeps its precedence. The critical block is placed after
      every request past the starvation age, even where that leaves the review
      ahead of it, so a newer override can never displace work that has waited.
    * A queue holding no waiting review is returned unchanged, because there is
      nothing for the critical request to overtake.

    A review is never itself moved: it is the thing being overtaken.
    """

    def _is_critical(pointer: Mapping[str, Any]) -> bool:
        points = _override(pointer)
        if points is None or is_review(pointer):
            return False
        if now is not None and _starved(stamp(pointer), now):
            return False
        return points >= _critical_level(pointer, config_for)

    criticals = [row for row in rows if _is_critical(row[0])]
    if not criticals:
        return list(rows)
    moved = {id(row[0]) for row in criticals}
    rest = [row for row in rows if id(row[0]) not in moved]
    insert: int | None = None
    for index, row in enumerate(rest):
        if is_review(row[0]):
            insert = index
            break
    if insert is None:
        return list(rows)
    if now is not None:
        for index, row in enumerate(rest):
            if _starved(stamp(row[0]), now) and index + 1 > insert:
                insert = index + 1
    return rest[:insert] + criticals + rest[insert:]


def _precedence(
    pointer: Mapping[str, Any],
    *,
    queued_at: datetime | None,
    now: datetime,
    review: bool,
) -> tuple[tuple[int, int], str]:
    """The urgency classes shared by admission and promotion.

    A review leads every other request, and within its own class the points its
    run held when it launched order two reviews. The run paid for its place and
    the review is what lets that run land, so a review of a prioritised run is
    admitted before an earlier one that nobody placed points on; the points ride
    the review's own queued record, written by the dispatch that composed it.
    Below both, ageing sits above priority on purpose, so a spent budget can
    move work ahead but cannot starve another session.

    Critical work is a separate move over this order, not a class within it: a
    request at or above its project's critical level is offered the slot ahead
    of a waiting review by :func:`_critical_ahead_of_reviews`, so ageing and
    the review-versus-its-run order keep exactly the classes below.
    """
    points = _override(pointer)
    if review:
        if points is not None:
            return (0, -points), f"delivered review at priority {points}"
        return (0, 0), "delivered review"
    if _starved(queued_at, now):
        return (1, 0), "ageing"
    if points is not None:
        return (2, -points), f"priority override {points}"
    return (3, 0), "session fair share; oldest request"


def fair_queue_order_details(
    requests: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    joined_at: Callable[[Mapping[str, Any]], datetime | None],
    is_review: Callable[[Mapping[str, Any]], bool],
    served: Mapping[str, int],
    consumes_turn: Callable[[Mapping[str, Any]], bool],
    config_for: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> list[tuple[Mapping[str, Any], str]]:
    """Serve urgency classes fairly, charging only requests that take a turn.

    Historical service and in-flight reservations are supplied by the queue's
    owner. Each urgency class starts from that snapshot, so taking an urgent
    request does not consume a lower class's session turn.
    """
    classes = defaultdict(list)
    for request in requests:
        stamp = joined_at(request)
        rank, reason = _precedence(
            request,
            queued_at=stamp,
            now=now,
            review=is_review(request),
        )
        classes[rank].append((request, stamp, reason))

    ordered = []
    for rank in sorted(classes):
        remaining = classes[rank]
        turns = Counter(served)
        while remaining:
            row = min(
                remaining,
                key=lambda row: (
                    turns[str(row[0].get("session") or "")],
                    row[1] or datetime.max.replace(tzinfo=UTC),
                    str(row[0].get("run_id") or ""),
                ),
            )
            request, _stamp, reason = row
            ordered.append((request, reason))
            remaining.remove(row)
            if consumes_turn(request):
                turns[str(request.get("session") or "")] += 1
    return _critical_ahead_of_reviews(
        ordered,
        now=now,
        config_for=config_for,
        is_review=is_review,
        stamp=joined_at,
    )


def _next_to_launch(
    rows: deque[tuple[datetime, int, Mapping[str, Any]]],
    keys: Mapping[int, tuple[Any, ...]],
    moment: datetime,
    config_for: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> tuple[datetime, int, Mapping[str, Any]]:
    """Take a delivered review, then aged work, then the highest priority.

    A review of a delivered run is what lets that run land, so it launches ahead
    of the session's queued implementation however long that has waited. The
    oldest row still anchors the session's place in the cross-session order, so
    the review does not make a long-waiting implementation read as fresh.

    Reviewedness is read by the module that owns the definition, imported here
    because the review-delivery module reads the run commands at import time.
    """
    from reckon.crew.recovery_review_delivery import _is_review_run

    def rank(row: tuple[datetime, int, Mapping[str, Any]]) -> tuple[Any, ...]:
        pointer = row[2]
        urgency, _reason = _precedence(
            pointer,
            queued_at=row[0],
            now=moment,
            review=_is_review_run(pointer),
        )
        roadmap = (
            (id(pointer) not in keys, keys.get(id(pointer), ()))
            if urgency == (3, 0)
            else ()
        )
        return urgency, roadmap, row[0], row[1]

    return min(rows, key=rank)


def admission_order_details(
    queued_pointers: Sequence[Mapping[str, Any]],
    live_pointers: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    config_for: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> list[tuple[Mapping[str, Any], str]]:
    """Rank requests and name the signal that placed each one.

    A pointer whose ``queued_at`` cannot be read is set aside rather than
    ranked: it has no arrival to place it by, and raising here would end every
    ordering pass, and with it every dispatch and review compose that ranks the
    queue, until someone rewrites the one record. The set-aside pointers are
    named by :func:`partition_placeable`, and the next pass orders them again,
    so repair is a rewritten pointer rather than a stopped queue.
    """
    from reckon.crew.recovery_review_delivery import _is_review_run

    if now.tzinfo is None:
        raise ValueError("now must have a timezone")
    moment = now.astimezone(UTC)

    placeable, set_aside = partition_placeable(queued_pointers)
    joined = [
        (parse_utc(pointer.get("queued_at")), index, pointer)
        for index, pointer in enumerate(placeable)
    ]
    if set_aside:
        _LOGGER.warning(
            "queued pointers with no readable queued_at set aside from ordering: %s",
            ", ".join(
                str(pointer.get("run_id") or "<no run id>") for pointer in set_aside
            ),
        )
    keys = _roadmap_priority_keys(placeable)
    joined.sort(key=lambda row: (row[0], row[1]))

    waiting = defaultdict(deque)
    for row in joined:
        pointer = row[2]
        waiting[(str(pointer.get("project") or ""), str(pointer["session"]))].append(
            row
        )

    occupancy = Counter(
        (str(pointer.get("backend") or ""), str(pointer.get("session") or ""))
        for pointer in live_pointers
        if str(pointer.get("phase") or "") not in _TERMINAL_RUN_PHASES
        and str(pointer.get("phase") or "") != "queued"
    )

    def _rank(group: tuple[str, str]) -> tuple[Any, ...]:
        oldest = waiting[group][0]
        launch = _next_to_launch(waiting[group], keys, moment, config_for)
        pointer = launch[2]
        # The urgency class leads, so a request the session placed points on is
        # chosen before the fair-share count of live runs: the points are the
        # points the budget charged for, and counting the session's running
        # workers first would rank the request its session paid for behind one
        # nobody prioritised. Occupancy still breaks ties inside a class.
        urgency, _reason = _precedence(
            pointer,
            queued_at=launch[0],
            now=moment,
            review=_is_review_run(pointer),
        )
        return (
            urgency,
            not _starved(oldest[0], moment),
            occupancy[(str(pointer.get("backend") or ""), group[1])],
            oldest[0],
            oldest[1],
        )

    def _project_rank(group: tuple[str, str]) -> tuple[Any, ...]:
        row = _next_to_launch(waiting[group], keys, moment, config_for)
        pointer = row[2]
        oldest = waiting[group][0][0]
        urgency, _reason = _precedence(
            pointer,
            queued_at=oldest,
            now=moment,
            review=_is_review_run(pointer),
        )
        override = _override(pointer)
        key = keys.get(id(pointer))
        return (
            urgency,
            not _starved(oldest, moment),
            override is None,
            -(override or 0),
            key is None,
            key or (),
            occupancy[(str(pointer.get("backend") or ""), group[1])],
            row[0],
            row[1],
        )

    ordered: list[tuple[Mapping[str, Any], str]] = []
    while waiting:
        first = min(waiting, key=_rank)
        project = first[0]
        candidates = [group for group in waiting if group[0] == project]
        group = min(candidates, key=_project_rank) if project else first
        row = _next_to_launch(waiting[group], keys, moment, config_for)
        waiting[group].remove(row)
        pointer = row[2]
        urgency, reason = _precedence(
            pointer,
            queued_at=row[0],
            now=moment,
            review=_is_review_run(pointer),
        )
        if urgency == (3, 0) and (key := keys.get(id(pointer))) is not None:
            rivals = [
                keys[id(other[2])]
                for rows in waiting.values()
                for other in rows
                if other[2].get("project") == project and id(other[2]) in keys
            ]
            rival = min(rivals) if rivals else None
            reason = (
                leading_signal(key, rival)
                if rival is not None and key < rival
                else "roadmap priority"
            )
        elif urgency == (3, 0):
            reason = "queued at (roadmap priority unavailable)"
        ordered.append((pointer, reason))
        occupancy[(str(pointer.get("backend") or ""), group[1])] += 1
        if not waiting[group]:
            del waiting[group]
    return _critical_ahead_of_reviews(
        ordered,
        now=moment,
        config_for=config_for,
        is_review=_is_review_run,
        stamp=lambda pointer: parse_utc(pointer.get("queued_at")),
    )


def admission_order(
    queued_pointers: Sequence[Mapping[str, Any]],
    live_pointers: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    config_for: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> list[Mapping[str, Any]]:
    """Rank queued pointers, charging each admission to its session's lane use.

    The caller supplies a snapshot from ``runs.list_live``. Queued and terminal
    pointers consume no lane slot; each selected queued pointer consumes one
    in the simulated order. A session keeps its join order, except that its
    reviews launch ahead of the implementations queued before them, and a
    request at or above its project's critical level leads both.
    """
    return [
        pointer
        for pointer, _reason in admission_order_details(
            queued_pointers, live_pointers, now=now, config_for=config_for
        )
    ]
