"""Fill the queue from the plans whose work may be queued.

A coordinator stops and its plans' sections stay unqueued, so the lane drains
while the plans still declare work. The admission service is the one process
that is always running, so on its own clock it files, through the whole-plan
dispatch, a request for every implementable section the queue read says may be
queued and that has none.

Filing is filed twice over rather than re-derived: the section-by-section
answer is :func:`reckon.crew.dispatch_batch.plan_queue_answers`, and the requests
are stored by :func:`reckon.crew.dispatch_batch.queue_plan`, which is what a
coordinator's own whole-plan dispatch calls. A section the read holds, a plan
another live session coordinates and a plan a coordinator has held are all left
alone by those two, in one vocabulary, so the service can never queue something
a coordinator's dispatch would have refused.

A pass costs one plan's parse per plan that has moved, not a project's. Each
plan carries an identity — its file's modification time and whether a plan hold
covers it — and a plan whose identity is unchanged is passed over without being
decoded. A project's first pass still parses every plan it holds (measured at
15.75 s for 40 plans and 120 sections), and a pass after one plan is edited
costs that plan alone. It is also right on its own terms: a plan whose sections
have not moved has nothing new to fill, and a request a coordinator dropped was
dropped deliberately.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any

#: The session requests filed by the service are recorded under when no live
#: coordinator owns the plan. It names the service rather than a person, so a
#: reader of the queue can tell work nobody asked for from work a session did.
SERVICE_SESSION = "admission-service"

#: How often one service process re-reads a project for runs it filed that a
#: session can now answer. Resolving a project's plan coordinators reads its
#: ledger and live set, which costs seconds on a large project, and a plan
#: gains a coordinator on a session's dispatch rather than on any clock, so a
#: half-hour reading delivers a stranded duty well inside the grace any of them
#: is given without spending a pass's budget on it every time.
ADOPTION_INTERVAL_SECONDS = 1800.0

#: How long one pass may spend filing before it launches what is queued. The
#: fill runs before the launch stage, and a cold fill (a fresh service image
#: remembers no plan) once took over half an hour, during which nothing
#: launched. Past this bound the rest of the plans are deferred to later passes;
#: at least one plan is always filed, so the fill still moves forward.
FILL_BUDGET_SECONDS = 120.0


def mounted_projects() -> dict[str, Path]:
    """Every project the operator has mounted, mapped to its docs directory."""
    from reckon.serve import load_mounts

    try:
        return load_mounts()
    except (OSError, ValueError):
        return {}


def _default_config(project: str, root: Path) -> Mapping[str, Any]:
    from reckon import flight

    return flight.resolve(project, checkout_path=str(root)).config


def _queueing_config(config: Mapping[str, Any]) -> Mapping[str, Any]:
    """A project's configuration as the fill reads it.

    The fill files a section into the queue, and the queue's own admission
    decides when that request may launch. Reading the plan-review gate in its
    enforcing mode here would leave a section whose review is owed with no
    request at all, and nothing files it when the review later lands: a pass
    holds and releases requests that exist. So the fill reads the gate in its
    reporting mode and files the section, and the admission pass judges the
    request against the gate itself — holding a request it will not launch
    until a stored review covers it.
    """
    from reckon import flight

    if not flight.plan_review_gate_enforces(config):
        return config
    reporting = dict(config)
    reporting[flight.PLAN_REVIEW_GATE_KEY] = flight.PLAN_REVIEW_GATE_DEFAULT
    return reporting


def _plan_identity(docs: Path, slug: str, held: bool) -> tuple[Any, ...]:
    """What one plan's sections and hold would have to move for a refill.

    A plan file's modification time is the cheapest identity that moves when a
    section is declared, delivered or edited, and whether the plan is held is
    what a hold or a release changes. Both are read per plan, so a pass after
    one plan moved refiles that plan rather than the project's whole set.
    """
    try:
        stamp = (docs / "plans" / f"{slug}.html").stat().st_mtime_ns
    except OSError:
        stamp = None
    return stamp, held


def _adopted(record: dict[str, Any], *, coordinator: str, at: str) -> dict[str, Any]:
    """A run the service filed, moved to the session that coordinates its plan.

    The request a service-filed run was launched from keeps naming the service
    in ``queued_by``, which is true, while ``session`` and the dispatch options'
    session move to the coordinator: every duty a run raises is routed by that
    field, and a run left under the service raises duties nobody reads.
    """
    if str(record.get("session") or "") != SERVICE_SESSION:
        return record
    updated = {**record, "session": coordinator}
    options = record.get("dispatch_options")
    if isinstance(options, Mapping) and options.get("session") == SERVICE_SESSION:
        updated["dispatch_options"] = {**options, "session": coordinator}
    updated["session_rehomed"] = {
        "from": SERVICE_SESSION,
        "to": coordinator,
        "at": at,
        "reason": "the plan's coordinator now answers for the run",
    }
    return updated


def adopt_service_runs(
    live: list[Mapping[str, Any]], ownership: Mapping[str, Any]
) -> list[dict[str, str]]:
    """Move each run the service filed to its plan's coordinator, where one exists.

    The service files a plan's requests under its own name when no session
    coordinates the plan, and a run filed so keeps that session through
    delivery: a refusal, a block or an owed review on it is then routed to the
    service, which answers nothing. Once the plan resolves to a coordinator —
    the session that dispatched or reviewed it — each such run is moved to that
    session, so its duties reach the one session that can act on them. A run
    whose plan still has no coordinator is left where it is.
    """
    from datetime import UTC, datetime

    from reckon.crew import runs
    from reckon.crew.node import CrewError
    from reckon.crew.plan_coordinator import _plan_token

    plans = ownership.get("plans") or {}
    stamp = datetime.now(UTC).isoformat()
    adopted: list[dict[str, str]] = []
    for pointer in live:
        if str(pointer.get("session") or "") != SERVICE_SESSION:
            continue
        node = pointer.get("node")
        node_plan = node.get("plan") if isinstance(node, Mapping) else ""
        plan = _plan_token(pointer.get("plan") or node_plan or pointer.get("plan_link"))
        coordinator = str((plans.get(plan) or {}).get("coordinator") or "")
        if not coordinator or coordinator == SERVICE_SESSION:
            continue
        run_id = str(pointer.get("run_id") or "")
        if not run_id:
            continue
        try:
            record = runs._mutate_pointer(
                run_id, partial(_adopted, coordinator=coordinator, at=stamp)
            )
        except (CrewError, OSError, ValueError):
            # A run that left the live set since it was listed has nothing
            # left to route.
            continue
        if record.get("session") == coordinator:
            adopted.append({"run_id": run_id, "plan": plan, "session": coordinator})
    return adopted


class PlanQueue:
    """File the requests a project's plans may have, remembering what it filed.

    One instance belongs to the service process: the record it keeps is what
    makes a pass cost a stat per plan rather than a parse per plan.
    """

    def __init__(self) -> None:
        self._filled: dict[tuple[str, str], dict[str, tuple[Any, ...]]] = {}
        self._adoption_read_at: dict[str, float] = {}

    def forget(self, project: str = "") -> None:
        """Drop the remembered identities, of one project or of every one."""
        if not project:
            self._filled.clear()
            return
        for key in [key for key in self._filled if key[0] == project]:
            del self._filled[key]

    def _adopt(self, project: str, root: Path) -> list[dict[str, str]]:
        """Move this project's service-filed runs to their plans' coordinators.

        The ownership read costs the project's ledger and live set, so it is
        taken only when the service has a run of its own there to move.
        """
        from reckon.crew import runs
        from reckon.crew.plan_coordinator import resolve_plan_coordinators

        try:
            live = list(runs.list_live(project=project))
        except Exception:  # noqa: BLE001 - an unreadable live set moves nothing
            return []
        if not any(str(row.get("session") or "") == SERVICE_SESSION for row in live):
            return []
        try:
            ownership = resolve_plan_coordinators(project, root=root, pointers=live)
        except Exception:  # noqa: BLE001 - no resolution moves nothing
            return []
        return adopt_service_runs(live, ownership)

    def fill(
        self,
        *,
        config_for: Callable[[str], Mapping[str, Any]] | None = None,
        queue: Callable[..., Mapping[str, Any]] | None = None,
        projects: Mapping[str, Path] | None = None,
        budget_seconds: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> dict[str, Any]:
        """File every request the mounted projects' plans may have.

        A project whose configuration turns the service's queueing off is
        reported and left alone. One plan's refusal is reported on that plan
        and does not end the pass: a plan whose sections cannot be stored —
        a project with no backend to queue for, a plan file that will not
        parse — must not keep every other plan out of the queue.
        """
        from reckon.crew import queue_edit, removals, runs
        from reckon.crew.dispatch_batch import queue_plan
        from reckon.crew.plan_coordinator import (
            _plans_and_owners,
            resolve_plan_coordinators,
        )

        store = queue if queue is not None else queue_plan
        catalogue = dict(projects) if projects is not None else mounted_projects()
        report: dict[str, Any] = {"projects": [], "queued": 0, "filed": []}
        budget = FILL_BUDGET_SECONDS if budget_seconds is None else budget_seconds
        started = clock()
        stored_any = False

        def spent() -> bool:
            return stored_any and clock() - started >= budget

        for project, docs in sorted(catalogue.items()):
            root = Path(docs).parent
            entry: dict[str, Any] = {"project": project, "plans": []}
            report["projects"].append(entry)
            if spent():
                # Nothing about this project is remembered, so the next pass
                # reads it as it would have been read here.
                entry["reason"] = "deferred: the pass's fill budget is spent"
                report["deferred"] = True
                continue
            read_at = self._adoption_read_at.get(project)
            if read_at is None or clock() - read_at >= ADOPTION_INTERVAL_SECONDS:
                # Read before the project's queueing setting: a run the service
                # filed needs a session to answer it whether or not the service
                # still files for the project.
                self._adoption_read_at[project] = clock()
                adopted = self._adopt(project, root)
                if adopted:
                    entry["adopted"] = adopted
            # The service's own pass names no callable, so its projects are
            # resolved per pass from each project's checkout.
            config_of = (
                config_for
                if config_for is not None
                else partial(_default_config, root=root)
            )
            try:
                config = config_of(project)
            except Exception as error:  # noqa: BLE001 - one layer cannot end a pass
                entry["error"] = f"config: {error}"
                continue
            from reckon import flight

            if not flight.service_queues_plans(config):
                entry["reason"] = "service queueing is off for this project"
                continue
            queue_config = _queueing_config(config)

            def config_for_queueing(
                _project: str, _config: Mapping[str, Any] = queue_config
            ) -> Mapping[str, Any]:
                """This project's configuration as the queue fill reads it."""
                return _config

            key = (project, str(root))
            remembered = dict(self._filled.get(key) or {})
            held = queue_edit.plan_holds(project)
            removal_identities = removals.refill_identities(project)
            moved: dict[str, tuple[Any, ...]] = {}
            slugs = _plans_and_owners(Path(docs))
            for slug in slugs:
                identity = (
                    *_plan_identity(Path(docs), slug, slug in held),
                    removal_identities.get(slug, ()),
                )
                moved[slug] = identity
                if remembered.get(slug) == identity:
                    entry["plans"].append({"plan": slug, "reason": "unchanged"})
            pending = [slug for slug in slugs if remembered.get(slug) != moved[slug]]
            # A plan whose store refused is left out of the remembered set, so
            # the next pass tries it again rather than waiting for its file to
            # move a second time.
            failed: set[str] = set()
            if not pending:
                self._filled[key] = moved
                entry["reason"] = "no plan has moved since this project was filled"
                continue
            try:
                live = list(runs.list_live(project=project))
            except Exception:  # noqa: BLE001 - an unreadable live set names nobody
                live = []
            try:
                ownership = resolve_plan_coordinators(project, root=root, pointers=live)
            except Exception:  # noqa: BLE001 - no resolution files nothing for it
                ownership = {"plans": {}}
            plans = ownership.get("plans") or {}
            for slug in pending:
                if spent():
                    # Left out of the remembered set, so a later pass files it.
                    failed.add(slug)
                    entry["plans"].append(
                        {"plan": slug, "reason": "deferred: fill budget spent"}
                    )
                    report["deferred"] = True
                    continue
                stored_any = True
                row = plans.get(slug) or {}
                # A plan keeps its coordinating session whether or not that
                # session is live at this moment: one that is between turns is
                # still the session the plan's requests belong to, and naming
                # the service here would move the request off the one session
                # whose obligation about it could still reach a person. The
                # service names itself only for a plan that has no coordinator.
                session = str(row.get("coordinator") or "") or SERVICE_SESSION
                try:
                    result = store(
                        project,
                        slug,
                        session=session,
                        config_for=config_for_queueing,
                        repo_root=root,
                        queued_by=SERVICE_SESSION,
                        live=live,
                        ownership=ownership,
                        automatic=True,
                    )
                except Exception as error:  # noqa: BLE001 - one plan cannot end a pass
                    failed.add(slug)
                    entry["plans"].append(
                        {"plan": slug, "error": str(error), "session": session}
                    )
                    continue
                filed = int(result.get("queued") or 0)
                plan_row = {
                    "plan": slug,
                    "session": session,
                    "queued": filed,
                    "skipped": int(result.get("skipped") or 0),
                    "refused": int(result.get("refused") or 0),
                }
                reserved = [
                    {
                        "section": row.get("section"),
                        "reason": str(row.get("reason") or ""),
                    }
                    for row in result.get("results") or ()
                    if isinstance(row, Mapping) and row.get("reserved")
                ]
                if reserved:
                    # A section held back because it is reserved for hand
                    # dispatch is named on the plan's own pass row, with the
                    # reason, so a reader can tell it from a section that was
                    # missed or refused.
                    plan_row["reserved"] = reserved
                entry["plans"].append(plan_row)
                if filed:
                    report["queued"] += filed
                    for queued in result.get("results") or ():
                        if queued.get("status") in ("queued", "awaiting-upstream"):
                            report["filed"].append(
                                {
                                    "run_id": queued.get("run_id"),
                                    "project": project,
                                    "plan": slug,
                                    "section": queued.get("section"),
                                }
                            )
            self._filled[key] = {
                slug: identity for slug, identity in moved.items() if slug not in failed
            }
        return report


#: The record one service process keeps of what it has already filled. It is
#: process-lifetime state rather than a file: a fresh image starts with none.
_PLAN_QUEUE = PlanQueue()


def fill_queue(
    *,
    config_for: Callable[[str], Mapping[str, Any]] | None = None,
    projects: Mapping[str, Path] | None = None,
) -> dict[str, Any]:
    """The pass's queue stage: file what may be filed, once per plan change."""
    return _PLAN_QUEUE.fill(config_for=config_for, projects=projects)


def forget_filled(project: str = "") -> None:
    """Forget which projects were filled, so the next pass reads them again."""
    _PLAN_QUEUE.forget(project)
