"""Answer the findings a plan nobody coordinates leaves open on its review.

A stored plan review's findings are answered by whoever answers for the plan:
a finding is acted on by changing the plan and committing the change, or
declined with a reason, and the answer is recorded on the review so the review
stops holding the plan's requests. For a plan a live session coordinates, that
session answers its own review. A plan no live session coordinates has nobody,
so every request its review holds waits on findings nobody will answer, and
the queue cannot move without a person.

This stage is the answering actor those requests are owed. It dispatches one
run for the newest live review that still has findings open, at most one per
pass, and the run answers every finding that review names. A review already
being answered is left to its run, and a plan a live session coordinates is
left to that session. After three review rounds of one plan that still leave a
finding unanswered, the stage raises one decision for the lead instead: at that
point the plan needs a ruling, not a fourth pass over the same prose.
"""

from __future__ import annotations

import hashlib
import json
import logging

from .queueing import SERVICE_SESSION
from .review_compose import (
    _composition_session,
    _held_for_review,
    _plan_has_live_coordinator,
)
from .shared import Any, Callable, Mapping, Path, Sequence

_LOGGER = logging.getLogger(__name__)

#: How many answering runs one pass may dispatch. One run answers one review,
#: and a plan holds its own requests for as long as that run takes, so a wave
#: of plans owing answers fills the lanes over several passes rather than all
#: at once.
MAX_ANSWERED_PER_PASS = 1

#: The number of consecutive review rounds that may leave a finding unanswered
#: before the plan needs the lead's ruling. The rule that the writer answers its
#: own review assumes a writer: a plan whose reviews keep coming back with an
#: unanswered finding has either a finding nobody will act on or prose the
#: reviewer and the plan disagree about, and another run answers neither.
ROUNDS_BEFORE_THE_LEAD = 3

#: The phrase the dispatch gate's refusal uses when a hold waits on findings a
#: stored review already raised. A hold naming a review still to be composed is
#: the other stage's business, and one naming neither is not a hold this stage
#: answers.
_UNANSWERED_MARKER = "finding(s) unanswered"

#: The prefix of the node id an answering run carries, so a later pass reads the
#: run already answering a plan's review rather than starting a second one
#: beside it.
ANSWER_NODE_PREFIX = "answers-of-"

#: The field a decision this stage raises carries, which is how a later pass
#: recognises its own open question without reading the question's prose.
DECISION_FIELD = "answer_review"

#: The lead's two rulings on that question.
ANSWER_OPEN = "answer-open-findings"
ACCEPT_OPEN = "accept-open-findings"
OPTIONS = [
    {"value": ANSWER_OPEN, "label": "Dispatch one more run to answer them"},
    {"value": ACCEPT_OPEN, "label": "Accept the plan with these findings open"},
]


def _identity(project: str, plan: str, review_run_id: str) -> str:
    """A stable key for one plan's review, safe to use in a name."""
    material = f"{project}\x00{plan}\x00{review_run_id}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:10]


def answering_node_id(project: str, plan: str, review_run_id: str) -> str:
    """The node id of the run that answers one stored review of a plan."""
    return f"{ANSWER_NODE_PREFIX}{plan}-{_identity(project, plan, review_run_id)}"


def _names_unanswered_findings(pointer: Mapping[str, Any]) -> bool:
    """Whether this hold waits on findings a stored review already raised."""
    hold = pointer.get("queue_hold")
    if not isinstance(hold, Mapping):
        return False
    return _UNANSWERED_MARKER in str(hold.get("detail") or "")


def _in_flight(live: Sequence[Mapping[str, Any]], project: str, plan: str) -> bool:
    """Whether a run answering any round of this plan's review is still live.

    The node id names the plan it serves, so a run dispatched for an earlier
    round of the same plan is recognised too: a second answering run beside the
    first would race it over the same prose, whatever review each was raised
    for.
    """
    prefix = f"{ANSWER_NODE_PREFIX}{plan}-"
    for pointer in live:
        if not isinstance(pointer, Mapping):
            continue
        if str(pointer.get("project") or "") != project:
            continue
        node = pointer.get("node")
        node_id = str(node.get("id") or "") if isinstance(node, Mapping) else ""
        if node_id.startswith(prefix):
            return True
    return False


def _plan_path(project: str, plan: str) -> Path | None:
    """The plan document this stage reads and the answering run edits."""
    from reckon import flight

    docs = flight.mounted_project_docs().get(project)
    if docs is None:
        return None
    path = Path(str(docs)) / "plans" / f"{plan}.html"
    return path if path.is_file() else None


def _open_findings(record: Mapping[str, Any], plan_path: Path | None) -> list[str]:
    """The unanswered findings of a review that hold something, in order.

    A finding the review raised on a unit it did not trace is an observation:
    it asks for no change to the plan and holds nothing, so it is absent here
    exactly as it is absent from the dispatch gate's own refusal.
    """
    from reckon.crew import plan_review

    grouped = plan_review.unanswered_findings_by_unit(record, plan_path=plan_path)
    found: list[str] = []
    for ids in grouped.values():
        for finding_id in ids:
            if finding_id not in found:
                found.append(finding_id)
    return found


def _live_open_reviews(
    records: Sequence[Mapping[str, Any]], plan_path: Path | None
) -> list[Mapping[str, Any]]:
    """The stored reviews still live and still carrying an open finding."""
    from reckon._plan_html import read_state_file
    from reckon.crew import plan_review, review_lifecycle

    state = read_state_file(plan_path) if plan_path is not None else None
    live: list[Mapping[str, Any]] = []
    for record in records:
        if str(record.get("status") or "") == plan_review.INCOMPLETE_STATUS:
            continue
        if not _open_findings(record, plan_path):
            continue
        if review_lifecycle.is_hot(record, plan_state=state, later_records=records):
            live.append(record)
    return live


def _unanswered_rounds(
    records: Sequence[Mapping[str, Any]],
    plan_path: Path | None,
    rubric: str,
) -> int:
    """How many consecutive rounds of one rubric left a finding unanswered.

    The walk starts at the newest stored review and stops at the first round of
    the same rubric that answered every finding it raised: an older round that
    still carries a finding is the history of the same disagreement rather than
    a new round of it. A review under another rubric reads the other subject,
    and so does a review that left out an item of its own rubric: neither is a
    round of this one, and both are passed over.
    """
    from reckon.crew import plan_review

    rounds = 0
    for record in reversed(list(records)):
        if str(record.get("rubric") or "") != rubric:
            continue
        if str(record.get("status") or "") == plan_review.INCOMPLETE_STATUS:
            continue
        if not _open_findings(record, plan_path):
            break
        rounds += 1
        if rounds >= ROUNDS_BEFORE_THE_LEAD:
            break
    return rounds


def _decision_id(project: str, plan: str, review_run_id: str) -> str:
    """The identity of the decision raised for one review of a plan."""
    return f"answer-review-{_identity(project, plan, review_run_id)}"


def _decision_record(
    project: str, plan: str, review_run_id: str
) -> dict[str, Any] | None:
    """The decision already recorded for this review, read from its own file.

    The listing every surface reads drops a decision once the lead answers it,
    so the file is read directly: whether a question was already answered is
    what decides whether this stage may dispatch again.
    """
    from reckon.crew import lead_decisions

    path = lead_decisions.decision_path(_decision_id(project, plan, review_run_id))
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return dict(record) if isinstance(record, Mapping) else None


def _open_plan_decision(project: str, plan: str) -> dict[str, Any] | None:
    """Any unanswered decision this stage raised for the plan.

    A decision is raised for one plan rather than one review, so a question
    still open from an earlier round holds every later round too: the lead is
    already being asked about this plan's findings.
    """
    from reckon.crew.run_paths import crew_home

    directory = crew_home() / "decisions"
    if not directory.is_dir():
        return None
    open_rows: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, Mapping):
            continue
        if not record.get(DECISION_FIELD):
            continue
        if str(record.get("project") or "") != project:
            continue
        if str(record.get("plan") or "") != plan:
            continue
        if record.get("withdrawn_by"):
            continue
        if str(record.get("choice") or "").strip():
            continue
        open_rows.append(dict(record))
    return open_rows[-1] if open_rows else None


def _held_requests(project: str, plan: str) -> list[str]:
    """The run ids of the requests this plan's review holds."""
    from reckon.crew import runs

    from .shared import held_on_plan_review

    try:
        live = runs.list_live(project=project)
    except OSError:
        return []
    held: list[str] = []
    for pointer in live:
        if not isinstance(pointer, Mapping):
            continue
        if not held_on_plan_review(pointer):
            continue
        node = pointer.get("node")
        named = str(node.get("plan") or "") if isinstance(node, Mapping) else ""
        if named != plan:
            continue
        run_id = str(pointer.get("run_id") or "")
        if run_id:
            held.append(run_id)
    return held


def _raise_decision(
    *,
    project: str,
    plan: str,
    review_run_id: str,
    findings: Sequence[str],
    section: str,
) -> dict[str, Any] | None:
    """Record the one decision a plan's unanswered findings need.

    The question names every open finding by id and the requests those findings
    hold, and offers the two rulings the lead can give. It is recorded under an
    identity derived from the review, so a later pass that reads the same
    review finds the question already asked rather than asking it again.
    """
    from reckon.crew import lead_decisions

    question = (
        f"Plan {plan!r} in project {project!r} has left findings unanswered "
        f"through {ROUNDS_BEFORE_THE_LEAD} review rounds. Answer the open "
        "findings, or accept the plan with them open?"
    )
    context = (
        f"Review {review_run_id!r} leaves {len(findings)} finding(s) "
        f"unanswered: {', '.join(findings)}. The plan's held requests cannot be "
        "released until each finding is acted on or declined, and another run "
        "over the plan's prose has not answered them."
    )
    risk = "the plan's requests stay held until the lead rules on these findings"
    try:
        decided = lead_decisions.record_decision_at(
            {
                "project": project,
                "session": SERVICE_SESSION,
                "plan": plan,
                "section": section,
                "question": question,
                "context": context,
                "options": [dict(option) for option in OPTIONS],
                "recommended": ANSWER_OPEN,
                "recommended_by": SERVICE_SESSION,
                "recommendation_source": "reviewer",
                "risk": risk,
                "held_requests": _held_requests(project, plan),
                DECISION_FIELD: {
                    "project": project,
                    "plan": plan,
                    "review_run_id": review_run_id,
                    "findings": list(findings),
                },
            },
            decision_id=_decision_id(project, plan, review_run_id),
        )
    except (ValueError, TypeError, OSError):
        _LOGGER.exception("raising the decision for %s/%s failed", project, plan)
        return None
    return decided


def _finding_line(finding: Mapping[str, Any]) -> str:
    """One brief line naming a finding by id, place and text."""
    finding_id = str(finding.get("id") or "").strip()
    place = str(finding.get("file") or "")
    line = str(finding.get("line") or "")
    if place and line:
        place = place + ":" + line
    text = str(finding.get("text") or "")
    return "- [" + finding_id + "] " + place + " " + text


def _write_brief(
    *,
    project: str,
    plan: str,
    review_run_id: str,
    records: Sequence[Mapping[str, Any]],
    findings: Sequence[str],
) -> Path:
    """Write the brief the answering run reads, and return its path."""
    from reckon.crew import plan_review

    wanted = set(findings)
    lines = [
        "Answer every finding the stored review " + review_run_id + " of plan",
        plan + " leaves open, in this run.",
        "",
        "A finding is answered one of two ways, and both are recorded on the",
        "review itself: act on it by editing the plan and committing the change,",
        "or decline it with a one-line reason. A finding left neither is",
        "unanswered, and continues to hold the plan's requests.",
        "",
        "Findings:",
    ]
    for record in records:
        for finding in record.get("findings") or ():
            if not isinstance(finding, Mapping):
                continue
            if str(finding.get("id") or "").strip() in wanted:
                lines.append(_finding_line(finding))
    command = "reckon crew review --project " + project + " --plan " + plan
    command += " --review-run " + review_run_id + " --answer "
    lines += [
        "",
        "Record an answer with one command per finding, run from the project's",
        "",
        "  " + command + "<id> --acted --note '<what changed>'",
        "  " + command + "<id> --declined '<reason>'",
        "",
        "Commit the edit before recording an acted answer, and name that commit",
        "in your manifest beside every id and the action you recorded for it.",
    ]
    text = "\n".join(lines) + "\n"
    directory = plan_review.review_report_directory(project, plan, review_run_id)
    path = Path(directory) / "answers" / "brief.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_scope(repo: Path, plan: str, project: str) -> list[str]:
    """The paths the answering run may change.

    The plan document is the one file an answer acts on, and the project's
    committed review tree is where the answer is recorded. Both are relative to
    the repository, because that is how a write path is claimed.
    """
    scope: list[str] = []
    plan_path = repo / "docs" / "plans" / (plan + ".html")
    if plan_path.is_file():
        scope.append("docs/plans/" + plan + ".html")
    review_dir = repo / "docs" / "state" / project / "reviews"
    if review_dir.is_dir():
        scope.append("docs/state/" + project + "/reviews")
    return scope


def _compose_node(
    *,
    project: str,
    plan: str,
    section: str,
    repo: Path,
    session: str,
    brief: Path,
    review_run_id: str,
    findings: Sequence[str],
):
    """The one node an answering run carries."""
    from reckon.crew.node import TaskNode

    named = ", ".join(findings)
    goal = (
        "answer the findings review " + review_run_id + " leaves open on plan " + plan
    )
    done_when = (
        "the stored review "
        + review_run_id
        + " of plan "
        + plan
        + " carries a response for every finding it leaves open ("
        + named
        + "): each acted on with the commit that answered it, or declined with a"
        + " reason; and the manifest lists every id with the action recorded for it"
    )
    return TaskNode(
        id=answering_node_id(project, plan, review_run_id),
        goal=goal,
        plan=plan,
        section=section,
        brief=str(brief),
        role="implement",
        spec_level="guided",
        done_when=done_when,
        write_paths=_write_scope(repo, plan, project),
        time_budget="30m",
        negative_control=(
            "the review carries an unanswered finding after the run: an answer"
            " recorded on the review is the only thing that answers it"
        ),
    )


def _dispatch(
    *,
    project: str,
    plan: str,
    section: str,
    repo: Path,
    session: str,
    brief: Path,
    review_run_id: str,
    findings: Sequence[str],
    config: Mapping[str, Any] | None,
    launcher: Callable[..., Any] | None,
) -> dict[str, Any]:
    """Launch the answering node and return its result."""
    import importlib

    node = _compose_node(
        project=project,
        plan=plan,
        section=section,
        repo=repo,
        session=session,
        brief=brief,
        review_run_id=review_run_id,
        findings=findings,
    )
    dispatch_module = importlib.import_module("reckon.crew.dispatch")
    return dispatch_module.dispatch(
        node=node,
        project=project,
        repo=str(repo),
        config=config,
        session=session,
        launcher=launcher,
        unreviewed_plan_override=True,
        watch_required=True,
        route="deterministic",
        # A queued request is relaunched by the admission pass from these
        # options, and the waiver above is not carried onto it: the option is
        # what stops the relaunch refusing the run for the review it answers.
        dispatch_options={"allow_unreviewed_plan": True},
    )


def _first_unit(record: Mapping[str, Any], plan_path: Path | None) -> str:
    """The first section a review's open findings block.

    The section is what a node is filed under and what a decision names, so it
    is read from the findings rather than guessed: a review whose open findings
    all sit on the document unit answers under no section, which is what a
    whole-document review is.
    """
    from reckon._plan_html import DOCUMENT_UNIT
    from reckon.crew import plan_review

    grouped = plan_review.unanswered_findings_by_unit(record, plan_path=plan_path)
    for unit in grouped:
        if unit != DOCUMENT_UNIT:
            return str(unit)
    return ""


def _decision_ruling(
    record: Mapping[str, Any] | None,
    *,
    review_run_id: str,
) -> str:
    """What a decision already recorded means for this review.

    ``ask`` would raise it, ``answer`` dispatches the one run the lead asked
    for, ``accept`` never dispatches, and ``wait`` means the question is still
    open or its one run has already been launched: whether a question was put
    to the lead is read from the record, so a pass cannot ask the same thing
    twice or answer one ruling with a second run.
    """
    if record is None:
        return "ask"
    choice = str(record.get("choice") or "").strip()
    if not choice:
        return "wait"
    if choice == ACCEPT_OPEN:
        return "accept"
    if choice == ANSWER_OPEN:
        return "wait" if record.get("resumed_by_run") else "answer"
    return "wait"


def _stamp_ruling(record: Mapping[str, Any], run_id: str) -> None:
    """Record that the lead's ruling to answer has been acted on."""
    from reckon.crew import lead_decisions

    updated = {**record, "resumed_by_run": run_id}
    updated["resumed_at"] = record.get("answered_at") or ""
    try:
        lead_decisions.close_decision_at(
            updated, decision_id=str(record.get("id") or "")
        )
    except (ValueError, TypeError, OSError):
        _LOGGER.exception("stamping the ruling on %s failed", record.get("id"))


def answer_unowned_plan_findings(
    live: Sequence[Mapping[str, Any]],
    *,
    config_for: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    config: Mapping[str, Any] | None = None,
    launcher: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    """Answer the open findings of the reviews unowned plans' holds wait on.

    One row is returned per answering run the stage dispatched, naming the plan,
    its review, the findings it was told to answer and the run it started. A
    refusal the dispatch reports is recorded on its row and ends nothing: the
    request stays held and the next pass tries again.

    ``live`` is the pass's own listing, so this stage reads no second copy of
    the queue. The plan is left alone when a live session coordinates it: that
    session answers its own review.
    """
    from reckon.crew import plan_review, runs

    rows = [
        row
        for row in _held_for_review(live)
        if _names_unanswered_findings(row["pointer"])
    ]
    if not rows:
        return []
    answered: list[dict[str, Any]] = []
    for row in rows:
        if len(answered) >= MAX_ANSWERED_PER_PASS:
            break
        project, plan = row["project"], row["plan"]
        pointer = row["pointer"]
        try:
            root = Path(str(pointer.get("repo") or ""))
            if _plan_has_live_coordinator(project, plan, root=root, live=live):
                continue
            plan_path = _plan_path(project, plan)
            if plan_path is None:
                continue
            records = plan_review.list_plan_reviews(project, plan_slug=plan)
            open_reviews = _live_open_reviews(records, plan_path)
            if not open_reviews:
                continue
            newest = open_reviews[-1]
            review_run_id = plan_review.review_name(newest)
            if not review_run_id:
                continue
            findings = _open_findings(newest, plan_path)
            if not findings:
                continue
            if _in_flight(live, project, plan):
                continue
            if _open_plan_decision(project, plan) is not None:
                continue
            decision = _decision_record(project, plan, review_run_id)
            ruling = _decision_ruling(decision, review_run_id=review_run_id)
            if ruling in ("accept", "wait"):
                continue
            if ruling == "ask":
                rounds = _unanswered_rounds(
                    records, plan_path, str(newest.get("rubric") or "")
                )
                if rounds >= ROUNDS_BEFORE_THE_LEAD:
                    section = _first_unit(newest, plan_path)
                    decided = _raise_decision(
                        project=project,
                        plan=plan,
                        review_run_id=review_run_id,
                        findings=findings,
                        section=section,
                    )
                    answered.append(
                        {
                            "plan": plan,
                            "project": project,
                            "review_run_id": review_run_id,
                            "findings": list(findings),
                            "dispatched": False,
                            "queued": False,
                            "decision": str((decided or {}).get("id") or ""),
                        }
                    )
                    continue
            session = _composition_session(pointer)
            resolved = (
                config
                if config is not None
                else (config_for(pointer) if config_for is not None else None)
            )
            if resolved is None:
                resolved = runs.resolved_tick_config(project)
            stated = str(pointer.get("repo") or "").strip()
            if stated:
                repo = Path(stated)
            else:
                found = plan_review._project_repo_root(project)
                if found is None:
                    continue
                repo = found
            section = _first_unit(newest, plan_path)
            brief = _write_brief(
                project=project,
                plan=plan,
                review_run_id=review_run_id,
                records=[newest],
                findings=findings,
            )
            report = _dispatch(
                project=project,
                plan=plan,
                section=section,
                repo=repo,
                session=session,
                brief=brief,
                review_run_id=review_run_id,
                findings=findings,
                config=resolved,
                launcher=launcher,
            )
            entry: dict[str, Any] = {
                "plan": plan,
                "project": project,
                "review_run_id": review_run_id,
                "findings": list(findings),
                "session": session,
                "dispatched": bool(report.get("dispatched")),
                "queued": bool(report.get("queued")),
                "run_id": str(report.get("run_id") or ""),
            }
            if report.get("reason"):
                entry["reason"] = str(report.get("reason"))
            if decision is not None and ruling == "answer":
                _stamp_ruling(decision, entry["run_id"])
            answered.append(entry)
        except Exception as exc:
            _LOGGER.exception(
                "answering the findings of unowned plan %s/%s failed", project, plan
            )
            answered.append(
                {
                    "plan": plan,
                    "project": project,
                    "error": type(exc).__name__ + ": " + str(exc),
                }
            )
    return answered
