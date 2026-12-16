"""Land delivered, accepted implementation runs from the admission service."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any

from reckon import checkout_trust, ledger
from reckon.crew import (
    landing_measure,
    measurement_history,
    recovery,
    reports,
    runs,
)
from reckon.crew.node import CrewError
from reckon.crew.open_run_index import operational_read
from reckon.crew.recovery_review_acceptance import _review_accepts_promotion
from reckon.crew.resume import hold_reason as delivery_hold_reason
from reckon.node_exclusive_lock import LockHeld, exclusive_lock

_run_srun = subprocess.run


class _LandedElsewhereError(Exception):
    """The selected run no longer needs a landing attempt here."""


def _ledger_row(pointer: Mapping[str, Any], run_id: str) -> Mapping[str, Any] | None:
    """The run's ledger row, or None when no row was written for it.

    A row exists for a run that was promoted, discarded or refused, so the row
    alone does not say the run has been promoted; ``promoted_revision`` does.

    The run store is where a promotion keeps the row, so it is read first. The
    per-run document beside the ledger is read only when the store holds no row
    for the run, for a project that still keeps one: a promotion no longer
    writes that document, and a landing that read it alone found no row for a
    run the store records as promoted and refused to declare its section.
    """
    from reckon import run_store

    project = str(pointer.get("project") or "")
    repo = str(pointer.get("repo") or "")
    try:
        stored = run_store.stored_run_rows(project, run_ids=[run_id])
    except run_store.UnreadableRunStoreError as exc:
        raise CrewError(f"ledger row unreadable for {run_id!r}: {exc}") from exc
    for candidate in stored or ():
        if isinstance(candidate, Mapping) and candidate.get("run_id") == run_id:
            return candidate
    row_path = ledger.run_path(project, run_id, ledger._run_ledger_root(project, repo))
    if not row_path.is_file():
        return None
    try:
        row = json.loads(row_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CrewError(f"ledger row unreadable for {run_id!r}: {exc}") from exc
    if not isinstance(row, Mapping) or row.get("run_id") != run_id:
        raise CrewError(f"ledger row names a different run: {row_path}")
    return row


def _promoted_row_head(pointer: Mapping[str, Any], run_id: str) -> str:
    """The revision the run's ledger row records it was promoted at, or ""."""
    row = _ledger_row(pointer, run_id) or {}
    return str(row.get("promoted_revision") or "").strip()


def _regenerated_delivery_paths(
    pointer: Mapping[str, Any], extra: Sequence[str] = ()
) -> set[str]:
    """Repository paths whose content the delivery does not claim to preserve.

    A path a node declared as regenerated, or one a coordinator names when the
    run is completed, is written wholesale by whatever produces it, so a
    landing judges every other changed path but leaves these out of the
    line-survival comparison. Both declarations are read here: the dispatch
    one from the node definition, the completion one passed in by the caller,
    because a landing that honoured only one would refuse the delivery it was
    asked to settle.
    """
    declared: list[str] = []
    try:
        node = runs.node_definition(pointer)
    except CrewError:
        node = {}
    declared.extend(str(value) for value in node.get("regenerate_paths") or ())
    declared.extend(str(value) for value in extra)
    return {
        posixpath.normpath(value.strip())
        for value in declared
        if value and str(value).strip()
    }


def _primary_carries_the_delivery(
    pointer: Mapping[str, Any],
    head: str,
    primary: str,
    *,
    regenerate_paths: Sequence[str] = (),
) -> tuple[str, str]:
    """Whether the primary branch already carries what this run delivered.

    ``("carried", "")`` answers a run whose reviewed head is an ancestor of the
    primary branch and every path its delivery changed is present there in the
    shape the change left it. ``("removed", reason)`` answers a head the branch
    carries while one of its changed paths was since removed or altered, which
    is a delivery the primary no longer carries. Every other answer — a head
    that is not an ancestor, an unreadable repository, branch or comparison —
    is ``("not-carried", reason)`` or ``("unverified", reason)``, and neither
    settles anything: a run is only settled on a positive reading.

    A path the run regenerates rather than edits is left out of the survival
    comparison: its content belongs to the merge that produced it, so the
    branch's copy differing from the head's is the expected outcome, not a
    dropped change.

    The ancestry is the pointer classification's own reading, so the lander and
    every other surface answer one question one way. The changed paths are
    judged by the merge reader that already decides whether a change survived a
    tree, so a deletion and a binary change are read as the addition beside
    them is.
    """
    from reckon.crew import landing_measure, merge, recovery_classification

    repo = Path(str(pointer.get("repo") or ""))
    if not repo.is_dir() or not head or not primary:
        return "unverified", "the repository, the head or the primary could not be read"
    try:
        on_branch = recovery_classification._head_on_primary_branch(
            repo, head, time.time()
        )
    except (OSError, ValueError) as exc:
        return "unverified", f"the head's ancestry could not be read: {exc}"
    if on_branch is None:
        return "unverified", "the head's ancestry could not be read"
    if on_branch is not True:
        return "not-carried", ""
    if head == primary:
        # The head is the branch's own tip, which is its own candidate rather
        # than a delivery merged into history; nothing here settles it.
        return "not-carried", ""
    base_sha = str(pointer.get("base_sha") or "").strip()
    if not base_sha:
        return "unverified", "the run records no base revision"
    try:
        markers = merge.change_markers(repo, base_sha, head)
    except (OSError, merge.MergeError, landing_measure.BaseCheckoutError) as exc:
        return "unverified", f"the run's changed paths could not be read: {exc}"
    if not markers:
        # A head with no change of its own — the run added nothing beyond its
        # base — is an ancestor of the primary for a reason other than a landed
        # delivery, so it keeps the ordinary path.
        return "not-carried", "the run delivered no change of its own"
    # A run that merged the primary in carries the primary's own changes from
    # before that merge in its base-to-head difference. Those are not the run's
    # delivery, and the primary may since have changed them again, so only the
    # paths the run's own commits touched are judged for survival.
    own = _paths_the_run_changed(repo, base_sha, head)
    if own is not None:
        for path in list(markers):
            if posixpath.normpath(path) not in own:
                markers.pop(path)
        if not markers:
            return "not-carried", "the run delivered no change of its own"
    regenerated = _regenerated_delivery_paths(pointer, regenerate_paths)
    for path in list(markers):
        if posixpath.normpath(path) in regenerated:
            markers.pop(path)
    try:
        refusals = merge.surviving_change_refusals(repo, primary, markers)
    except (OSError, merge.MergeError, landing_measure.BaseCheckoutError) as exc:
        return "unverified", f"the run's changed paths could not be read: {exc}"
    if refusals:
        return "removed", "; ".join(refusals)
    return "carried", ""


def _paths_the_run_changed(repo: Path, base_sha: str, head: str) -> set[str] | None:
    """The paths the run's own commits touched between its base and its head.

    The run's own commits are the non-merge commits on the head's first-parent
    line; a merge of the primary into the run sits on that line, and the
    primary's commits it brings in sit only behind its second parent. ``None``
    means the history could not be read, and the caller then judges every
    changed path, as it did before.
    """
    try:
        listed = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "log",
                "--first-parent",
                "--no-merges",
                "--name-only",
                "--format=",
                f"{base_sha}..{head}",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode != 0:
        return None
    return {
        posixpath.normpath(line.strip())
        for line in listed.stdout.splitlines()
        if line.strip()
    }


#: A carried delivery's settlement answers: its pointer was retired, or it is
#: held because its workspace could not be released.
CARRIED_SETTLED = "settled"
CARRIED_HELD = "held"


def settle_a_carried_delivery(
    pointer: Mapping[str, Any], row: Mapping[str, Any] | None
) -> tuple[str, str]:
    """Retire a run whose delivery the primary branch already carries.

    The caller has already read the delivery as carried, so nothing is
    promoted, measured, gated or merged again: the ledger keeps the row the
    first promotion wrote, with the verdict recorded there. The workspace is
    released through the same integrated release a completed merge uses, and
    only then is the pointer removed.

    A carried delivery with no ledger row is recorded before anything is
    released: the row names the commit on the primary branch that carries the
    run's head, so a delivery the branch holds is never settled into no record
    at all. A row that cannot be written holds the run and its pointer where
    they are.

    ``("settled", "")`` means the pointer is gone. ``("held", reason)`` means
    the delivery is carried but its ledger row or workspace could not be
    written, so the pointer stays and the caller reports the refusal it returns.
    """
    from reckon.crew import pending_landing, recovery
    from reckon.crew.stage_receipts import record_stage

    run_id = str(pointer["run_id"])
    repository = Path(str(pointer.get("repo") or ""))
    primary = _primary_revision(pointer)
    if row is None:
        head, _tree = recovery._review_head_and_tree(pointer)
        row, recorded_refusal = pending_landing.record_a_carried_delivery(
            pointer, run_id
        )
        if row is None:
            _record_attempt(
                run_id,
                head=head,
                guard=recorded_refusal,
                status="refused",
                previous=pointer.get("admission_landing"),
            )
            return CARRIED_HELD, recorded_refusal
    retired, _release, refusal = pending_landing._release_integrated_pointer(
        pointer,
        repository,
        primary,
        row,
    )
    if retired != pending_landing.POINTER_RETIRED:
        return CARRIED_HELD, refusal or (
            "the settled run's workspace could not be released"
        )
    record_stage(run_id, "landing")
    return CARRIED_SETTLED, ""


def _landed_elsewhere(pointer: Mapping[str, Any], run_id: str) -> bool:
    """Read current ownership, not the live-set snapshot used for selection."""
    try:
        runs.read_pointer(run_id)
    except CrewError:
        if not runs.pointer_path(run_id).is_file():
            return True
        raise
    return _ledger_row(pointer, run_id) is not None


# A revision as a manifest entry may spell it: hexadecimal, at least the
# seven characters git abbreviates to.
_REVISION = re.compile(r"[0-9A-Fa-f]{7,40}")

#: Seconds before a refusal that is environmental — a measurement bound that
#: was exceeded, or a base checkout that could not be built — is judged again.
#: Neither says anything about the run's code, so the run must be re-read even
#: though its code and review have not moved.
RETRY_BACKOFF_SECONDS = 900.0

#: The cap on that back-off. It doubles per repeated timeout, and without a cap
#: a run stuck on a permanently slow host would drift out of reach.
RETRY_BACKOFF_CAP_SECONDS = 6 * 60 * 60.0


def _delivered_revision(entries: Sequence[Any]) -> str:
    """The revision the last ``manifest_commits`` entry names, or "".

    A worker writes its commits however its manifest reads to it: a bare
    revision, a revision with its subject after it, or several revisions on one
    line. An entry whose every token is a revision is a bare list and its last
    token is the delivered commit. Any other entry leads with the revision and
    carries a subject after it, so its first token is the commit — and only
    while that token really is a revision. A subject word that happens to be
    hexadecimal (``deadbeef``), or an entry that leads with prose, therefore
    never stands in for a commit: the answer is "" so no head is guessed, and
    the caller reports the entry it could not read.
    """
    if not entries:
        return ""
    tokens = str(entries[-1] or "").split()
    if not tokens:
        return ""
    if all(_REVISION.fullmatch(token) for token in tokens):
        return tokens[-1]
    first = tokens[0]
    return first if _REVISION.fullmatch(first) else ""


def _unreadable_entry_guard(entries: Sequence[Any]) -> str:
    """A refusal naming the manifest commits entry no revision could be read
    from, or "" when there is no entry to name.

    An entry the parser cannot read is the run's own defect, not an absence of
    work: it is reported on the live pointer with the entry quoted, so a
    coordinator can correct the manifest instead of the run disappearing from
    the pass with nothing written down.
    """
    if not entries:
        return ""
    entry = str(entries[-1] or "").strip()
    if not entry:
        return ""
    return (
        "delivered revision: the manifest commits entry "
        f"{entry!r} names no revision at its head"
    )


def _unreadable_entry_holds(
    previous: Mapping[str, Any] | None, head: str, guard: str, code_stamp: str
) -> bool:
    """Whether this head already carries this refusal under this code."""

    if not isinstance(previous, Mapping):
        return False
    return (
        previous.get("status") == "refused"
        and recovery.same_revision(str(previous.get("head") or ""), head)
        and str(previous.get("guard") or "") == guard
        and bool(code_stamp)
        and str(previous.get("code_stamp") or "") == code_stamp
    )


#: The two review tiers a delivered run can owe. The code review is the run
#: review every landing reads; the figure review judges the rendered artifacts a
#: run that changed a figure produces, and is filed under its own rubric.
CODE_REVIEW_TIER = "code"
FIGURE_REVIEW_TIER = "figure"


def _head_stands_past_the_delivery(
    pointer: Mapping[str, Any], head: str, delivered: str
) -> bool:
    """Whether the standing head carries the delivered revision behind it.

    A resumed worktree gains commits the manifest's last ``commits`` entry does
    not name, and this pass judges the run at the head it stands at. That head
    has no review of its own yet, so the ordinary path holds it for the review
    of the head it stands at instead of dropping the run with no verdict. A
    head that does not carry the delivery behind it is not this run's work and
    is left to the guard that already refused it.
    """
    if not head or not delivered:
        return False
    from reckon.crew import merge

    repo_text = str(pointer.get("repo") or "").strip()
    if not repo_text:
        return False
    try:
        return merge._is_ancestor(Path(repo_text), delivered, head)
    except (OSError, ValueError):
        return False


def _owed_review_tiers(pointer: Mapping[str, Any]) -> list[str]:
    """Every review tier this run owes at its head, in the order it is read.

    The tier rule is the review reflex's own — the one it dispatches by — so the
    lander and the reflex cannot disagree about which reviews a run owes. A
    delivered run always owes its code review, and owes a figure review exactly
    when its commits add or change a figure image. The change list is that one
    helper's answer, so both sides read the same list: an own-commit range git
    cannot produce is read from the base-to-head pair instead, and only a run
    whose history can be compared neither way answers no figure review owed. A
    lander waiting on a review the reflex would never dispatch would hold the
    run forever, so the two must answer alike.
    """
    from reckon.crew.recovery_review_dispatch import _changed_figure_paths

    tiers = [CODE_REVIEW_TIER]
    try:
        images = _changed_figure_paths(pointer)
    except (OSError, ValueError):
        images = []
    if images:
        tiers.append(FIGURE_REVIEW_TIER)
    return tiers


def _review_for_tier(
    project: str, run_id: str, head: str, tree: Path | None, tier: str
) -> tuple[dict[str, Any] | None, str]:
    """The stored review one tier owes at ``head``, and any other head seen.

    The code tier is read through the selection the classifier and promotion
    share, so the lander, the classifier and the gate all treat one record as
    the evidence about a revision. The figure tier is read through the helper
    promotion's own figure guard uses: the text-review selection excludes figure
    records by design, so reading it through that selection answers with the
    wrong subject, and reading it through any other reader lets the lander judge
    a record promotion never consults.
    """
    from reckon.crew import promotion_checks
    from reckon.crew.recovery_review_subject import (
        review_described_head,
        select_review_for_head,
    )

    if tier != FIGURE_REVIEW_TIER:
        return select_review_for_head(project, run_id, head, tree=tree)
    # The guard that refuses a promotion for a figure finding reads the newest
    # figure record through this owner, so the lander reads the same record:
    # judging an earlier one here would let the lander wait on, or land on,
    # evidence promotion never consults. The owner answers ``None`` for both a
    # run carrying no figure review and one whose record cannot be parsed, so
    # the absence is resolved here, through the owner's own account of which
    # files it could not read: a record nobody could parse may hold an
    # undisposed blocking finding, and taking it for no record at all is a
    # fail-open.
    record = promotion_checks._newest_figure_review(project, run_id)
    if record is not None:
        # The figure tier is judged at the delivered head like the code tier.
        # The newest figure record is the one a run's later re-review replaced,
        # so a record left over from an earlier head is reported as the head it
        # covers rather than read as this head's evidence.
        described = review_described_head(record, tree=tree)
        if described and not recovery.same_revision(described, head):
            return None, described
        return record, ""
    unreadable = promotion_checks._unreadable_figure_review_records(project, run_id)
    if unreadable:
        raise _UnreadableFigureReviewError(unreadable)
    return None, ""


class _UnreadableFigureReviewError(Exception):
    """A figure review exists for the run and could not be parsed.

    It carries the owner's own account of the files it met and could not read,
    so the awaiting record names the record rather than reporting an absence.
    """

    def __init__(self, records: Sequence[Mapping[str, str]]) -> None:
        self.records = [dict(entry) for entry in records]
        super().__init__(
            "; ".join(f"{entry.get('path')}: {entry.get('error')}" for entry in records)
        )


def _undisposed_figure_findings(review: Mapping[str, Any] | None) -> str:
    """Render the blocking findings a stored figure review leaves open.

    The severity and the disposition are read through the one owner that
    decides both, which is the list promotion's figure guard refuses on, so the
    lander holds a run for exactly the findings the gate would refuse it for.
    """
    from reckon.crew import promotion_checks
    from reckon.crew import repair as repair_module

    if not isinstance(review, Mapping):
        return ""
    blocking = repair_module.blocking_findings(review)
    if not blocking:
        return ""
    return promotion_checks._describe_blocking_findings(blocking)


def _review_tier_is_complete(tier: str, review: Mapping[str, Any] | None) -> bool:
    """Whether a stored review of this tier holds every measure its rubric asks.

    The code tier is judged by the acceptance rule the landing already applies,
    so an incomplete or finding-bearing text review is not re-judged here. A
    figure review is not scored on the text dimensions. It is judged by the
    store's delivery contract for its rubric — a record met mid-write is still
    incomplete — and by whether it leaves a blocking finding undisposed, which
    is the predicate promotion's own figure guard uses. A figure review that
    passes the delivery contract but still holds an open blocking finding is
    not complete: it names a defect the figure fixes, so landing on it would
    carry that defect to the primary branch.
    """
    from reckon.crew import repair as repair_module
    from reckon.crew import review as review_module
    from reckon.crew.recovery_review_subject import _review_missing_measures

    if tier != FIGURE_REVIEW_TIER:
        return _review_accepts_promotion(review)
    record = review or {}
    # A figure record is measured by its own rubric: a record that names the
    # delivered head but carries no verdict for one of its items left that
    # measure unchecked, so it is incomplete however clean the fields the
    # store's own write-time contract checks. The missing measure is the field
    # a refusal names.
    return (
        not review_module.review_record_refusals(record)
        and not _review_missing_measures(record)
        and not repair_module.blocking_findings(record)
    )


def figure_review_refusal(
    project: str, run_id: str, head: str, *, tree: Path | None = None
) -> str:
    """Why a run's figure review does not accept the delivered head, in detail.

    The figure guard used to answer every one of its refusals with one sentence
    that named neither the record it read nor the revision that record covered:
    a run whose figure review was never stored, one whose review judged an
    earlier head, and one whose review missed a rubric measure were
    indistinguishable to a coordinator reading the refusal. This says which of
    the three it met — the record path or that none is stored, the head the
    record covers beside the delivered head, and the rubric field or blocking
    finding that failed — so the repair is the one the refusal asks for.

    The absence and the unreadable record are told apart through the owner that
    promotion's own guard uses, never by catching a read error: a record nobody
    could parse may hold an undisposed blocking finding, and reporting it as no
    record at all would invite a landing on evidence nobody read.
    """
    from reckon.crew import promotion_checks
    from reckon.crew import repair as repair_module
    from reckon.crew import review as review_module
    from reckon.crew.recovery_review_subject import (
        _review_missing_measures,
        review_described_head,
    )

    path, record = review_module.stored_record(
        project, run_id, rubric=review_module.FIGURE_REVIEW_RUBRIC
    )
    if record is None:
        unreadable = promotion_checks._unreadable_figure_review_records(project, run_id)
        if unreadable:
            return (
                f"run {run_id!r} cannot be promoted: it carries a figure review "
                "that cannot be read — "
                f"{promotion_checks._describe_read_failures(unreadable)} — so no "
                "figure verdict can be shown to cover the delivered head "
                f"{head}"
            )
        return (
            f"run {run_id!r} cannot be promoted: the delivered head {head} "
            "carries no figure review — none is stored — so the figure review "
            "must be dispatched and stored at this head before the run lands"
        )
    covered = review_described_head(record, tree=tree)
    if covered and not recovery.same_revision(covered, head):
        return (
            f"run {run_id!r} cannot be promoted: the figure review stored at "
            f"{path} covers head {covered} while the delivered head is {head}, "
            "so the stored verdict does not answer the work being landed: "
            "re-dispatch the figure review against the delivered head"
        )
    reasons: list[str] = []
    reasons.extend(
        f"the rubric field {item!r} carries no verdict"
        for item in _review_missing_measures(record)
        if item != "status"
    )
    if str(record.get("status") or "") != "parsed":
        reasons.append(
            f"its status is {str(record.get('status') or '(none)')!r} rather "
            "than 'parsed'"
        )
    reasons.extend(
        f"the record is incomplete: {reason}"
        for reason in review_module.review_record_refusals(record)
    )
    blocking = repair_module.blocking_findings(record)
    if blocking:
        reasons.append(
            "it carries a blocking finding with no disposition: "
            + promotion_checks._describe_blocking_findings(blocking)
        )
    covered_label = covered or "(no revision recorded)"
    return (
        f"run {run_id!r} cannot be promoted: the figure review stored at {path} "
        f"covers head {covered_label} beside the delivered head {head}, but it "
        "does not accept the head: " + "; ".join(reasons)
    )


def _owed_review_stamp(
    reviews: Mapping[str, Mapping[str, Any] | None],
) -> str:
    """The identity of every owed review record a judgement was made on.

    A refusal states the record it read, and holds while that record is
    unchanged. Reading only the code review would leave a run refused for a
    figure review it owed held after that review was stored: the stamp would
    not move and the refusal would stand over an absence that no longer
    exists. Keying the stamp on each owed tier's record makes storing the
    missing review a change the next pass reads as a reason to judge again.
    """
    from reckon.crew.plan_review import _digest

    return _digest(
        {
            str(tier): (_review_stamp(review) if review is not None else "")
            for tier, review in reviews.items()
        }
    )


def _review_reflex_state(
    pointer: Mapping[str, Any], tier: str = CODE_REVIEW_TIER
) -> tuple[str, str]:
    """The review reflex's own state for one tier, as ``(state, detail)``.

    A run waiting for its review is not a run with nothing to say: the reflex
    either dispatched a review or was refused, and it writes which onto the run
    it acted for. Reading that record beside the waiting run is what turns a
    silent skip into a verdict a coordinator can act on. A run carrying no
    record at all has not been picked up yet, which is reported as a refusal to
    dispatch with that reason rather than as an absence of state.

    Each tier has its own dispatch field, so a run waiting on its figure review
    reports the figure reflex's attempt rather than the code review's, which
    would name a dispatch that has already produced the review being read.
    """
    from reckon.crew.recovery_review_dispatch import (
        FIGURE_REVIEW_DISPATCH_FIELD,
        REVIEW_DISPATCH_FIELD,
    )

    field = (
        FIGURE_REVIEW_DISPATCH_FIELD
        if tier == FIGURE_REVIEW_TIER
        else REVIEW_DISPATCH_FIELD
    )
    recorded = pointer.get(field)
    if not isinstance(recorded, Mapping):
        return "refused", "the review reflex has recorded no attempt for this run"
    if str(recorded.get("status") or "") == "dispatched":
        return "dispatched", ""
    reason = str(recorded.get("reason") or "").strip()
    return "refused", reason or str(recorded.get("status") or "")


def _awaiting_review_holds(
    previous: Mapping[str, Any] | None,
    head: str,
    state: str,
    detail: str,
    code_stamp: str,
    tier: str = CODE_REVIEW_TIER,
    *,
    stale_head: str = "",
    read_error: str = "",
    findings: str = "",
    unreadable: Sequence[Mapping[str, str]] = (),
) -> bool:
    """Whether this head already carries this awaiting-review record."""

    if not isinstance(previous, Mapping):
        return False
    return (
        previous.get("status") == "awaiting-review"
        and recovery.same_revision(str(previous.get("head") or ""), head)
        and str(previous.get("review_state") or "") == state
        and str(previous.get("review_detail") or "") == detail
        and str(previous.get("awaiting_tier") or CODE_REVIEW_TIER) == tier
        and str(previous.get("stale_head") or "") == stale_head
        and str(previous.get("review_read_error") or "") == read_error
        and str(previous.get("review_findings") or "") == findings
        and list(previous.get("unreadable_reviews") or ()) == list(unreadable)
        and bool(code_stamp)
        and str(previous.get("code_stamp") or "") == code_stamp
    )


def _record_awaiting_review(
    run_id: str,
    pointer: Mapping[str, Any],
    *,
    head: str,
    code_stamp: str,
    review_stamp: str,
    tier: str = CODE_REVIEW_TIER,
    stale_head: str = "",
    read_error: str = "",
    findings: str = "",
    unreadable: Sequence[Mapping[str, str]] = (),
) -> None:
    """Record that this head's landing waits on one review tier.

    The run is not refused and not landed: it has a verdict, and the verdict
    names the tier it waits for and that tier's reflex state. Writing it once
    per head, tier and reflex state keeps a pass that runs every 30 seconds
    from rewriting the pointer for a run whose situation has not moved.

    The tier is filed under ``awaiting_tier``, never ``review_tier``: that key
    on the run record and the ledger holds the light, full or none sweep tier,
    so one name would hold two vocabularies and a reader of either would have
    to guess which it read.

    ``stale_head`` names a revision the tier's stored record describes instead
    of this one, so the record reports two revisions that disagree rather than
    an absence — it is a revision and never an error message, so a store read
    that raised is recorded in ``review_read_error`` instead. ``findings``
    names the undisposed blocking findings an existing review holds, and
    ``unreadable`` names the figure-record files that could not be parsed: each
    is the fact that explains the wait, kept apart from the others.
    """
    state, detail = _review_reflex_state(pointer, tier)
    if _awaiting_review_holds(
        pointer.get("admission_landing"),
        head,
        state,
        detail,
        code_stamp,
        tier,
        stale_head=stale_head,
        read_error=read_error,
        findings=findings,
        unreadable=unreadable,
    ):
        return

    def mutation(record: dict[str, Any]) -> dict[str, Any]:
        record["admission_landing"] = {
            "head": head,
            "status": "awaiting-review",
            "awaiting_tier": tier,
            "review_state": state,
            "review_detail": detail,
            "code_stamp": code_stamp,
            "review_stamp": review_stamp,
        }
        if stale_head:
            record["admission_landing"]["stale_head"] = stale_head
        if read_error:
            record["admission_landing"]["review_read_error"] = read_error
        if findings:
            record["admission_landing"]["review_findings"] = findings
        if unreadable:
            record["admission_landing"]["unreadable_reviews"] = [
                dict(entry) for entry in unreadable
            ]
        return record

    runs._mutate_pointer(run_id, mutation)


def _landing_code_stamp() -> str:
    """The content identity of the code that judges a landing.

    A refusal is a judgement made by a rule, so it holds only for the rule that
    made it: the stamp covers the package the landing pass runs from and moves
    when that code lands as a commit. An identity that cannot be read records
    nothing, so the next pass judges the refusal again rather than trusting a
    judgement it cannot place.
    """
    from reckon.crew.follower_registration import follower_code_stamp

    try:
        return follower_code_stamp()
    except (OSError, ValueError):
        return ""


def _review_stamp(review: Mapping[str, Any] | None) -> str:
    """The identity of the review record a judgement was made on, or "".

    Keyed on the record's content, so a reviewer who answers a finding, records
    a disposition or corrects a score rewrites the identity and the next pass
    reads the record as it now stands. A run with no readable record has no
    identity to keep, and an empty one never matches.
    """
    if not isinstance(review, Mapping):
        return ""
    from reckon.crew.plan_review import _digest

    return _digest(review)


#: The refusals that say the measurement could not be taken rather than that
#: the run is wrong. A timeout is a population that outgrew its bound on this
#: host, and a base-checkout failure is a scratch tree that could not be built;
#: neither is a finding about the delivered code, so neither holds without a
#: retry.
_ENVIRONMENTAL_GUARDS = (
    "landing measure unreadable: the base checkout could not be built",
)

#: The refusal a measurement states when its arm never reached the code, so no
#: verdict was taken. It names what the build lacked — a lock pin the cache does
#: not hold — and is retried like the other environmental guards
#: (:func:`_is_environmental`).
_UNMEASURED_GUARD = "landing measure unmeasured: "


def _is_environmental(guard: str) -> bool:
    """Whether a guard states an environmental failure rather than a finding.

    A refusal whose guard is a timeout, a base-checkout failure or an arm that
    could not run on a node with exhausted storage is judged again on a
    back-off, and a re-measurement excludes the node that could not run it; a
    refusal for an added regression, a blocking finding or a merge conflict
    stays hold until the code or the review moves.
    """
    text = str(guard or "")
    if text.startswith(_ENVIRONMENTAL_GUARDS):
        return True
    if text.startswith(_UNMEASURED_GUARD):
        # A measurement that could not be taken belongs to the host: an arm's
        # build could not reach a dependency its lock pins: a cache, a node's
        # disk or the node itself. Nothing about the delivery was read, so
        # another attempt once the back-off has elapsed is what a reader owes
        # it, and the refusal names what the build lacked.
        return True
    if (
        text.startswith("landing measure unreadable: ")
        and " arm could not run on " in text
    ):
        return True
    if (
        text.startswith("landing measure unreadable: ")
        and landing_measure.JOB_ENDED in text
    ):
        # The scheduler ended the measurement job before it wrote its result,
        # so the reading belongs to the host and the delivery was never read:
        # the same head is measured again once the retry's wait has elapsed.
        return True
    return (
        text.startswith("landing measure unreadable: ")
        and "exceeded its" in text
        and text.endswith("bound")
    )


#: The measurement refusals a second measurement of the same head, command and
#: primary reproduces. Each states a property of the delivery's own armed
#: command or scope rather than of the host it ran on: the node names no test
#: file for a scoped command, the run armed no command at all, or it records no
#: base revision to compare against. Re-measuring any of them spends a suite run
#: and refuses the same way, so they are held until an input the kind reads
#: moves: the head and armed command at least, the primary too when a measurement
#: ran, and the base revision for the kind that names none. The reasons are the
#: constants the measurement
#: raises them from, so the text matched here cannot drift from the text raised.
_REPRODUCIBLE_MEASUREMENT_GUARDS = landing_measure.REPRODUCIBLE_REFUSAL_REASONS


def _landing_command(pointer: Mapping[str, Any]) -> str:
    """The command a landing measures a run with; see :func:`landing_measure.landing_command`."""
    return landing_measure.landing_command(pointer)


def _reproducible_measurement_kind(guard: str) -> str:
    """The reproducible reason a guard carries, or ``""`` when it carries none.

    The reason is the constant the measurement raised, so the caller can key the
    hold on the inputs that particular refusal depends on rather than on one
    fixed set: a run that armed no command has no measurement to compare against
    a primary, and a run that records no base revision becomes readable the
    moment one is recorded.
    """
    text = str(guard or "")
    for prefix in (
        landing_measure.UNREADABLE_GUARD_PREFIX,
        landing_measure.UNMEASURED_GUARD_PREFIX,
    ):
        if not text.startswith(prefix):
            continue
        for reason in _REPRODUCIBLE_MEASUREMENT_GUARDS:
            if text.startswith(prefix + reason) or (
                prefix == landing_measure.UNMEASURED_GUARD_PREFIX and reason in text
            ):
                return reason
    return ""


def _is_reproducible_measurement_refusal(guard: str) -> bool:
    """Whether a refusal states a limit the same delivery repeats.

    A reproducible refusal comes from the delivery's own scope, so only a change
    to an input it reads can make it readable. An environmental refusal, a
    finding and a missing review are all excluded: the first is retried on its
    back-off, and the other two are judged again when the rule or record that
    made them moves.
    """
    return bool(_reproducible_measurement_kind(guard))


def _reproducible_refusal_holds(
    previous: Mapping[str, Any] | None,
    *,
    head: str,
    command: str,
    primary: str,
    base: str,
) -> bool:
    """Whether a reproducible measurement refusal still describes this delivery.

    The inputs compared are the ones the refusal kind depends on, all of them
    kept on the refusal record: every kind reads the head and armed command, the
    no-node-test-file refusal also reads the primary it was measured against,
    and the no-base-revision refusal also reads the base revision — so recording
    a base the run previously lacked releases the hold and measures it again.
    A run that armed no command reads only its head, because its empty command
    is the whole refusal and there is no measurement whose primary matters.
    """
    if not isinstance(previous, Mapping) or previous.get("status") != "refused":
        return False
    kind = _reproducible_measurement_kind(str(previous.get("guard") or ""))
    if not kind:
        return False
    if not recovery.same_revision(str(previous.get("head") or ""), head):
        return False
    if str(previous.get("command") or "") != command:
        return False
    if kind == landing_measure.REASON_ARMED_NO_SUITE_COMMAND:
        return True
    if kind == landing_measure.REASON_NO_BASE_REVISION:
        return str(previous.get("base") or "") == base
    return str(previous.get("primary") or "") == primary


#: The refusals whose cause clears without anyone acting, each naming the
#: condition the run waits on. A promotion refused for one of these is owed a
#: retry, not a coordinator: the figure review a run owes is filed by the review
#: reflex, a measurement receipt is written by the job that has just ended, and
#: acceptance's inputs stop moving once the repair or disposal that moved them
#: settles. A refusal that states a finding — an added regression, a blocking
#: figure finding, a review that does not pass its own rubric — names something
#: the run must repair, so no clock ends it and it is raised as one.
AWAITED_FIGURE_REVIEW_CAUSE = "the figure review this run owes is not stored yet"
AWAITED_MEASUREMENT_CAUSE = "the measurement receipt is not readable yet"
AWAITED_INPUTS_CAUSE = "the run's acceptance inputs are still moving"

_STORED_FIGURE_REVIEW_REFUSAL = re.compile(
    r"^the stored figure review does not accept this head\b"
)


def refusal_waits_on_a_figure_review(reason: str) -> bool:
    """Whether the refusal is the figure guard's, which clears when it files.

    Only the figure tier waits: a missing code review is dispatched by the
    reflex and a stored one that rejects the head is judged against the text
    rubric, so neither is a record that simply has not been written yet.
    """
    return bool(_STORED_FIGURE_REVIEW_REFUSAL.match(str(reason or "")))


def transient_refusal_cause(reason: str) -> str:
    """The condition a promotion refusal waits on, or ``""`` for a finding.

    A measurement refusal waits only while its receipt could not be opened or
    parsed, not when the receipt exists and states a finding, because a second
    read of a written receipt answers the same way.
    """
    from reckon.crew.recovery_review_acceptance import INPUTS_MOVED_REASON

    text = str(reason or "")
    if text.startswith(INPUTS_MOVED_REASON):
        return AWAITED_INPUTS_CAUSE
    if (
        "measurement job " in text
        and landing_measure.RECEIPT_UNREADABLE in text
        and not any(finding in text for finding in landing_measure.RECEIPT_FINDINGS)
    ):
        return AWAITED_MEASUREMENT_CAUSE
    return ""


#: The promotion guard a passing gate raises when the check it rests on is
#: missing a required field, and the word that introduces the field list.
_GATE_CHECK_GUARD = "a passing gate requires the check that produced it"

_GATE_CHECK_MISSING = re.compile(r"missing ([^\n;]+)")


def _manifest_evidence_remedy(pointer: Mapping[str, Any]) -> str:
    """The repair a gate refusal owes when promotion reads no manifest evidence.

    Promotion fills a passing gate's check through ``_fresh_manifest``, which
    ignores a manifest no newer than the attempt's
    ``manifest_baseline_mtime_ns`` — a run
    resumed onto a stale file has delivered nothing this attempt. No field can
    then be recovered from the manifest however well its cited log reads, so the
    remedy names the write the coordinator owes rather than a record to add to a
    log the promotion never opens.
    """
    manifest_path = str(pointer.get("manifest_path") or "").strip()
    present, fresh = runs._manifest_freshness(pointer)
    if present and fresh:
        return ""
    where = f"the manifest at {manifest_path}" if manifest_path else "no manifest"
    if not present:
        return (
            f"the promotion reads no gate evidence because this run has {where}: "
            "write the manifest for this attempt with its status, gate command "
            "and test_logs, so the landing reads the delivered evidence"
        )
    return (
        f"the promotion ignores {where} because it is not newer than this "
        "attempt began (manifest_baseline_mtime_ns): rewrite the manifest for "
        "this attempt — its status, gate command and test_logs — so the landing "
        "reads the delivered evidence, rather than editing the gate log alone"
    )


def _gate_log_cited_by_manifest(pointer: Mapping[str, Any]) -> str:
    """The gate log a run's own manifest cites, resolved beside the manifest.

    The selection is the promotion's own: ``_default_gate_evidence_from_manifest``
    is what fills a passing gate's check from a run's manifest, so a remedy
    naming a log names exactly the file a promotion would read — by the same
    freshness rule and the same first-entry choice — rather than a second copy
    of that rule drifting from it.
    """
    from reckon.crew.promotion_records import _default_gate_evidence_from_manifest

    try:
        check, _commits = _default_gate_evidence_from_manifest(
            pointer, verdict="passed", gate_check=None, commits=()
        )
    except (OSError, ValueError):
        return ""
    return str(check.get("log_path") or "").strip()


def _log_ends_in_exit_record(log_path: str) -> bool | None:
    """Whether a gate log's last line is a terminal ``EXIT=<n>`` record.

    ``None`` when the log cannot be read, because an absent file is not a log
    whose exit line is wrong, and the remedy must not assert a shape nobody
    read. The reader is the promotion's own, so a remedy never tells an author
    to write a line the gate would not accept.
    """
    from reckon.crew.promotion_evidence import _recorded_exit_status

    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return _recorded_exit_status(text) is not None


def _gate_check_remedy(pointer: Mapping[str, Any], missing: Sequence[str]) -> str:
    """The one action that supplies each field a gate check is missing.

    The refusal's own words name only the absent field, and a coordinator who
    reads "missing exit_status" goes looking at the promotion command when the
    defect is usually the gate log's last line. Naming the log the manifest
    cites and the record it must end in turns that search into one edit.
    """
    stale = _manifest_evidence_remedy(pointer)
    if stale:
        return stale
    if "exit_status" in missing:
        log_path = _gate_log_cited_by_manifest(pointer)
        if log_path and _log_ends_in_exit_record(log_path) is False:
            return (
                f"the gate log {log_path} does not end in a terminal EXIT=<n> "
                "record, so the promotion has no exit status to read: re-run the "
                "gate with its output captured and `echo EXIT=$?` written last, "
                f"so {log_path} ends in a line reading EXIT=<n>"
            )
        return (
            "the promotion's gate check carries no exit_status: make the gate "
            "log the manifest cites end in a terminal EXIT=<n> record, or pass "
            "--gate-exit-status <n>"
        )
    if "command" in missing:
        return (
            "the promotion's gate check names no command: write the command a "
            "shell was given on the manifest's `tests:` line, or pass "
            "--gate-command '<command>'"
        )
    if "log path or digest" in missing:
        return (
            "the promotion cites no gate log: pass --gate-log-path <path> "
            "naming the file the gate's output was captured to"
        )
    return ""


def _landing_remedy(pointer: Mapping[str, Any], guard: str) -> str:
    """The action a landing refusal's guard calls for, or "" when it names none.

    Only a guard this module can state a remedy for gets one: a guard it does
    not understand is left exactly as recorded rather than given a remedy that
    may be wrong.
    """
    if _GATE_CHECK_GUARD not in str(guard or ""):
        return ""
    match = _GATE_CHECK_MISSING.search(str(guard))
    if match is None:
        return ""
    missing = [part.strip() for part in match.group(1).split(",") if part.strip()]
    return _gate_check_remedy(pointer, missing)


def _retry_backoff(attempts: int) -> float:
    """Seconds to wait before judging an environmental refusal again.

    The wait doubles per repeated timeout and is capped, so a run whose host
    was briefly slow is retried soon while one that keeps timing out is retried
    no more often than the cap allows.
    """
    count = max(1, int(attempts or 1))
    try:
        waited = RETRY_BACKOFF_SECONDS * (2 ** (count - 1))
    except OverflowError:
        return RETRY_BACKOFF_CAP_SECONDS
    return min(waited, RETRY_BACKOFF_CAP_SECONDS)


def _retry_due(previous: Mapping[str, Any]) -> float | None:
    """When an environmental refusal recorded on the run may be judged again.

    ``None`` when the record carries no failure time, which is what a refusal
    stored before the retry clock was kept leaves: it says nothing about when
    it was made, so the run is judged once more rather than held on a guess.
    """
    failed_at = previous.get("failed_at")
    if isinstance(failed_at, bool) or not isinstance(failed_at, (int, float)):
        return None
    attempts = previous.get("attempts")
    count = (
        1 if isinstance(attempts, bool) or not isinstance(attempts, int) else attempts
    )
    return float(failed_at) + _retry_backoff(count)


def _refusal_holds(
    previous: Mapping[str, Any],
    code_stamp: str = "",
    review_stamp: str = "",
    now: float | None = None,
) -> bool:
    """Whether a recorded refusal still stands under this code and record.

    A refusal states the rule that made it and the record it read, and holds
    while both are unchanged. The one exception is a refusal whose guard is
    environmental: a timeout or a base-checkout failure is retried once its
    back-off has elapsed, with the code and the review unchanged, because
    waiting for either to move would hold a run behind a busy host. A refusal
    recorded before the stamps were kept carries none of them, so it says
    nothing about the current rule and the run is judged once more. A dissolved
    landing group never holds either: it released its members to be judged on
    their own, and neither stamp moves to release them again.
    """
    from reckon.crew.pending_landing import DISSOLVED_GROUP_GUARD

    if str(previous.get("guard") or "").startswith(DISSOLVED_GROUP_GUARD):
        return False
    if not code_stamp or not review_stamp:
        return False
    if (
        str(previous.get("code_stamp") or "") != code_stamp
        or str(previous.get("review_stamp") or "") != review_stamp
    ):
        return False
    if not _is_environmental(str(previous.get("guard") or "")):
        return True
    due = _retry_due(previous)
    if due is None:
        return False
    return (time.time() if now is None else float(now)) < due


def _refusal_attempts(
    previous: Mapping[str, Any] | None, *, head: str, guard: str
) -> int:
    """How many times this head has been refused for the same kind of failure.

    Only an environmental refusal counts a repeat: a further timeout on the
    same head at the same kind of failure doubles its back-off, while a refusal
    for a finding starts the count again because it is a different judgement.
    """
    if not isinstance(previous, Mapping) or previous.get("status") != "refused":
        return 1
    if not recovery.same_revision(str(previous.get("head") or ""), head):
        return 1
    earlier = str(previous.get("guard") or "")
    if not (_is_environmental(earlier) and _is_environmental(guard)):
        return 1
    recorded = previous.get("attempts")
    count = (
        1 if isinstance(recorded, bool) or not isinstance(recorded, int) else recorded
    )
    return max(1, count) + 1


def _record_attempt(
    run_id: str,
    *,
    head: str,
    guard: str,
    status: str,
    code_stamp: str = "",
    review_stamp: str = "",
    previous: Mapping[str, Any] | None = None,
    remedy: str = "",
    command: str = "",
    primary: str = "",
    base: str = "",
    now: float | None = None,
) -> None:
    """Keep a refusal on the live run, with what made it, so a later pass can
    tell a refusal that still stands from one the current rule would reverse.

    The record also keeps when the refusal was made and how many times this
    head has been refused for an environmental failure, because that pair is
    what a retry's back-off is counted from and how far it doubles. The armed
    command, the primary revision and the base revision are kept for a
    reproducible measurement refusal, which holds until the inputs its kind
    reads move. They are kept even when empty: a run that armed no command has
    an empty command, and a run that records no base revision has an empty
    base, and omitting either would leave the hold unable to match the refusal
    it describes.
    """

    def mutation(pointer: dict[str, Any]) -> dict[str, Any]:
        pointer["admission_landing"] = {
            "head": head,
            "guard": guard,
            "status": status,
            "code_stamp": code_stamp,
            "review_stamp": review_stamp,
            "attempts": _refusal_attempts(previous, head=head, guard=guard),
            "failed_at": time.time() if now is None else float(now),
            "command": command,
            "primary": primary,
            "base": base,
        }
        if remedy:
            pointer["admission_landing"]["remedy"] = remedy
        return pointer

    try:
        runs._mutate_pointer(run_id, mutation)
    except CrewError:
        if runs.pointer_path(run_id).exists():
            raise
        runs._write_json(
            runs.run_dir(run_id) / "admission-landing.json",
            mutation({})["admission_landing"],
        )


def _record_suite_evidence(
    run_id: str, measured: landing_measure.Measurement, *, promoted: bool = False
) -> None:
    """Keep the measurement where a later reader can open it.

    The live pointer loses this at promotion, so the run's own directory holds
    the pair as well.
    """

    record = measured.as_dict()
    directory = runs.run_dir(run_id) / "landing-measure"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "measurement.json").write_text(
        json.dumps(record, indent=2, sort_keys=True), encoding="utf-8"
    )
    # The population rate outlives the run: a later landing sizes its first arm
    # from what this project's populations actually cost, even after this run's
    # pointer has been retired and nothing of it is live.
    measurement_history.record(record, str(record.get("project") or ""))

    def mutation(pointer: dict[str, Any]) -> dict[str, Any]:
        pointer["suite_evidence"] = record
        return pointer

    if not promoted:
        runs._mutate_pointer(run_id, mutation)


def _measurement_path(run_id: str) -> Path:
    return runs.run_dir(run_id) / "landing-measure" / "measurement.json"


def _stored_measurement(
    run_id: str,
    head: str,
    command: str,
    primary: str = "",
    pointer: Mapping[str, Any] | None = None,
) -> landing_measure.Measurement | None:
    """The measurement already recorded for this head, or ``None``.

    A record is reusable for its delivered head, command and primary revision.
    A primary that has moved since is reusable when every commit between the
    two leaves the measured inputs unchanged, because such a move cannot change
    what the pair measured; any other move rebuilds the candidate and measures
    again. The candidate identity is required so the merge can consume exactly
    what was measured.

    A record the measurement could not be taken for is not one: it states the
    bound the arm exceeded or the failure to build the base tree, and reusing
    it would refuse the retry the back-off exists to allow. Such a head is
    measured again, under the bound its own timed-out arm has just widened.
    """
    if not command:
        return None
    try:
        record = json.loads(_measurement_path(run_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, Mapping):
        return None
    if str(record.get("head") or "") != head:
        return None
    if str(record.get("command") or "") != command:
        return None
    if str(record.get("unreadable") or ""):
        return None
    if str(record.get("unmeasured") or ""):
        # A measurement that took no verdict is retried rather than reused: the
        # build's missing input may have arrived since.
        return None
    if primary:
        population = record.get("population")
        if not isinstance(population, Mapping) or not population.get("candidate_sha"):
            return None
        measured_main = str(population.get("main_sha") or "")
        if measured_main != primary and not _moved_primary_keeps_the_measurement(
            _pointer_or_read(run_id, pointer), measured_main, primary
        ):
            return None
    return landing_measure.Measurement.from_dict(record)


def _pointer_or_read(
    run_id: str, pointer: Mapping[str, Any] | None
) -> Mapping[str, Any]:
    """The pointer a caller supplied, or the run's own when it supplied none."""
    if pointer is not None:
        return pointer
    try:
        return runs.read_pointer(run_id)
    except (OSError, ValueError, CrewError):
        return {}


def _measurement_record(run_id: str) -> dict[str, Any] | None:
    """One run's stored measurement, or ``None`` when it carries none."""
    try:
        record = json.loads(_measurement_path(run_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return dict(record) if isinstance(record, Mapping) else None


def _attempt_note(directory: Path):
    """The note one measurement leaves about the arm it is about to run.

    A measurement submitted as one scheduler job writes nothing until that job
    returns, so a job the scheduler ends at its limit takes the whole reading
    with it: the next attempt has no elapsed time, no file count and therefore
    no rate to price its arms from, and it runs them under the floor again and
    is ended the same way. The note is written before each population arm runs,
    so the attempt that dies still names the population it read and the bound
    it had to read it in. It is a reading of the *bound*, not of the arm's
    cost — the arm never finished — and a later attempt treats it as the least
    its population costs.
    """

    def note(files: int, workers: int, limit: float) -> None:
        from reckon._store import write_json_atomically

        try:
            write_json_atomically(
                directory / "attempt.json",
                {
                    "files": int(files),
                    "workers": int(workers),
                    "limit_seconds": float(limit),
                },
            )
        except OSError:
            # A note that cannot be written leaves the attempt exactly as it
            # was: the retry keeps the floor rather than the landing refusing.
            return

    return note


def _record_timed_out_attempt(
    run_id: str, job: Mapping[str, Any], reason: str, project: str = ""
) -> bool:
    """Keep what a job the scheduler ended had measured, for the retry's size.

    A measurement job that is cancelled at its time limit leaves no result, so
    nothing of the attempt reaches the run's record and the retry is sized at
    zero. What the attempt did leave is the note it wrote before its arm ran,
    naming the population it was reading and the workers it read with, and the
    job's own bound, which is how long it ran before the scheduler ended it.
    Recorded as a population arm, that pair prices the retry's arms from what
    the timed-out attempt cost, so the retry is submitted above the floor that
    ended it instead of under the same floor again.
    """
    request_path = Path(str(job.get("request_path") or ""))
    # Each attempt is submitted into a directory of its own, named when it was
    # written, so a note in this request's directory is this attempt's note and
    # no earlier attempt can supply one.
    note_path = request_path.parent / "attempt.json"
    try:
        note = json.loads(note_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(note, Mapping):
        return False
    files = note.get("files")
    workers = note.get("workers")
    # What the attempt cost is how long the job ran before the scheduler ended
    # it, not the arm's own bound: an arm killed by its job had been running for
    # the whole of the job's bound, and the arm's bound says only what it was
    # allowed. The note's bound is the fallback for a job record that kept none.
    limit = job.get("bound_seconds") or note.get("limit_seconds")
    if (
        isinstance(files, bool)
        or not isinstance(files, (int, float))
        or files <= 0
        or isinstance(workers, bool)
        or not isinstance(workers, (int, float))
        or workers <= 0
        or isinstance(limit, bool)
        or not isinstance(limit, (int, float))
        or limit <= 0
    ):
        return False
    arm = {
        "command": [],
        "exit_status": None,
        "failure_ids": [],
        "log_path": str(job.get("log_path") or ""),
        "timed_out": True,
        "elapsed_seconds": float(limit),
        "file_count": int(files),
        "workers": int(workers),
        "estimated_seconds": 0.0,
        "job_id": str(job.get("job_id") or ""),
    }
    record = {
        "command": str(job.get("command") or ""),
        "head": str(job.get("head") or ""),
        "project": str(project or ""),
        "execution": "slurm",
        "suite": {},
        "population": {"files": [], "base": arm, "head": dict(arm)},
        "isolated": {},
        # The attempt took no verdict, so no reader may reuse it as evidence;
        # its arms are read for one thing only, the rate they price.
        "unreadable": reason,
    }
    directory = runs.run_dir(run_id) / "landing-measure"
    earlier = _measurement_record(run_id)
    if earlier is not None:
        if not str(earlier.get("unreadable") or ""):
            # A readable record is evidence about this run, and an attempt the
            # scheduler ended produced nothing to replace it with.
            return False
        known = max(
            (
                float(record.get("elapsed_seconds") or 0.0)
                for _section, record in landing_measure._arm_records(earlier)
            ),
            default=0.0,
        )
        if known >= float(limit):
            # An earlier attempt already bought a longer reading of this
            # population; a shorter one must not shrink the retry's bound.
            return False
    try:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "measurement.json").write_text(
            json.dumps(record, indent=2, sort_keys=True), encoding="utf-8"
        )
    except OSError:
        return False
    return True


def _pass_history(
    pointers: Sequence[Mapping[str, Any]], project: str
) -> list[dict[str, Any]]:
    """This project's stored measurements, read once for a whole landing pass.

    A bound is sized from how long this project's populations actually take, so
    the history is the measurement record of each of the project's own live
    runs — not a walk of the runs directory, which holds thousands of other
    projects' and promoted runs' entries and is on shared storage. The pass
    reads this once and hands the same list to every run it measures, so the
    number of reads is the project's run count rather than the directory's
    entry count.
    """
    records: list[dict[str, Any]] = measurement_history.stored(project)
    if not project:
        return records
    for pointer in pointers:
        if str(pointer.get("project") or "") != project:
            continue
        record = _measurement_record(str(pointer.get("run_id") or ""))
        if record is not None:
            records.append(record)
    return records


def _merge_conflicts(pointer: Mapping[str, Any], head: str) -> list[str]:
    """The paths on which the run's head conflicts with the primary branch.

    Read through ``git merge-tree``, which builds the merged tree without
    touching the checkout or moving the branch, so a conflicting run is refused
    before anything is written to the branch. An instrument that cannot answer —
    an unresolvable head, a checkout that is not a work tree — returns no
    conflict here and the landing step itself reports the failure, because
    inventing a conflict would refuse a run git never judged.
    """
    repo = Path(str(pointer.get("repo") or "").strip())
    if not head or not repo.is_dir():
        return []
    from reckon.crew import merge

    try:
        with merge.scratch_object_store(repo) as objects:
            _merged_tree, conflicts = merge._merge_tree(
                repo,
                str(pointer.get("merge_primary_revision") or "HEAD"),
                head,
                objects=objects,
            )
    except (merge.MergeError, OSError):
        return []
    return merge.refusing_conflicts(conflicts)


def _measure_config(pointer: Mapping[str, Any]) -> Mapping[str, Any]:
    """Read measurement settings from the project checkout, before scratch trees."""
    from reckon import flight

    try:
        resolved = flight.resolve(
            str(pointer.get("project") or "") or None,
            checkout_path=str(pointer.get("repo") or "") or None,
        )
    except (OSError, ValueError, flight.FlightConfigError):
        return {}
    return resolved.config


def _measure_timeout(pointer: Mapping[str, Any]) -> float:
    """The wall-clock bound per measurement subprocess, from flight config."""
    return landing_measure.measure_timeout(_measure_config(pointer))


def _primary_revision(pointer: Mapping[str, Any]) -> str:
    """Pin the checkout revision the automatic landing would merge into."""
    from reckon.crew import merge

    try:
        return merge._rev_parse(Path(str(pointer.get("repo") or "")), "HEAD")
    except (OSError, merge.MergeError):
        return ""


#: The committed paths a measurement reads. A commit that leaves every one of
#: them unchanged cannot change what a delivered run was measured against, so
#: the measurement still stands and is re-applied to the primary it was taken
#: on rather than repeated. The catalogue is named separately from the package
#: because it lives under ``docs/`` yet is read by the running product, and the
#: dependency pins and the tests are named because a suite pair runs the
#: product's own tests against the product's own pins.
_MEASURED_INPUT_PATHS = (
    "reckon",
    "tests",
    "pyproject.toml",
    "uv.lock",
    checkout_trust.CATALOGUE_RELATIVE_PATH,
)


def _measured_product_tree(repo: Path, revision: str) -> tuple[str, ...] | None:
    """Git's own names for the measured inputs at ``revision``, or ``None``.

    One ``ls-tree`` answers for every path whether or not it exists, so a
    checkout that legitimately carries no catalogue reads as absent at both
    revisions rather than as a failure. A non-zero exit is git declining to
    answer, and ``None`` says so: an identity that cannot be read must not be
    mistaken for an unchanged one.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "ls-tree", revision, "--", *_MEASURED_INPUT_PATHS],
            capture_output=True,
            text=True,
            timeout=checkout_trust.IMPORT_PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    named: dict[str, str] = {}
    for line in result.stdout.splitlines():
        metadata, _, path = line.partition("\t")
        fields = metadata.split()
        if len(fields) >= 3:
            named[path] = fields[2]
    return tuple(named.get(path, "") for path in _MEASURED_INPUT_PATHS)


def _moved_primary_keeps_the_measurement(
    pointer: Mapping[str, Any], measured_main: str, primary: str
) -> bool:
    """Whether main moved only by commits that cannot change the measurement.

    A landing measures a delivery against the primary revision it merges onto,
    and every later commit used to discard that measurement, so a main moving
    with plan edits and review records defered every reviewed run indefinitely.
    A commit touching only files outside the measured inputs leaves the
    population, its tests and its pins exactly as measured, and the merged
    product the measurement judged is the one the landing will still produce.

    The package side is read through :func:`checkout_trust.committed_reckon_tree`,
    which names the content of ``reckon/`` at ``HEAD`` -- the primary being
    landed onto -- so a package commit is judged by the same content identity
    the fleet's reload readers use. Anything this cannot read is not judged
    unchanged: a measurement is reused only on a positive answer.
    """
    if not _REVISION.fullmatch(measured_main or "") or not _REVISION.fullmatch(
        primary or ""
    ):
        return False
    if measured_main == primary:
        return True
    repo = Path(str(pointer.get("repo") or ""))
    if not repo.is_dir():
        return False
    measured_tree = _measured_product_tree(repo, measured_main)
    primary_tree = _measured_product_tree(repo, primary)
    if measured_tree is None or primary_tree is None or measured_tree != primary_tree:
        return False
    current_package = checkout_trust.committed_reckon_tree(repo)
    return current_package is not None and current_package == measured_tree[0]


def _landing_test_files(
    pointer: Mapping[str, Any], changed: Sequence[str], tree: Path
) -> list[str]:
    """The test files the landing's suite pair runs.

    The node's own fenced test paths come first, as the armed command was
    resolved from them. A node whose write scope names no test file, which a
    batch entry taking its scope from section prose often is, still delivered
    the tests its done-when asked for, so the test files the delivery changed
    are measured instead of refusing the landing as having nothing to run. Only
    files pytest can collect and that are present in the measured tree are
    named, so a fixture is not handed to the runner and a deleted test is not
    passed to it.
    """
    from reckon.crew import delivery_scope

    return delivery_scope.changed_test_files(pointer, changed, tree)


def _tests_only_checkout(config: Mapping[str, Any] | None) -> dict[str, bool]:
    """Ask for a tests-only tree when the arms build their own trees on a partition.

    An in-place measure runs its arms in the local tree, so it keeps the full
    checkout and the call keeps its plain form.
    """
    if landing_measure.measures_on_partition(config):
        return {"tests_only": True}
    return {}


def _no_measured_input_delivery(
    repo: Path,
    head: str,
    primary: str,
    command: str,
    project: str,
) -> landing_measure.Measurement:
    """The record of a delivery that changes none of the measured inputs.

    The landing still needs the merge candidate its publication merges, so the
    candidate is built exactly as a measured delivery's would be. Only the base
    and head suite arms are omitted: both run the same suite over a product
    neither revision's change reaches, so a pair would measure nothing the other
    arm did not already state.
    """
    from reckon.crew import merge

    candidate = head
    if primary and primary != head:
        try:
            candidate = merge.build_merge_commit(
                repo,
                primary,
                head,
                "merge: integrate the measured delivery",
                "Combine the reviewed delivery with the pinned primary revision "
                "for landing.",
            )
        except (OSError, merge.MergeError) as exc:
            raise landing_measure.BaseCheckoutError(
                f"the merge candidate could not be built: {exc}"
            ) from exc
    return landing_measure.Measurement(
        command=command,
        suite={"no_measured_input_changed": landing_measure.NO_MEASURED_INPUT_REASON},
        population={"main_sha": primary, "candidate_sha": candidate},
        head=head,
        project=project,
        no_measured_input_changed=landing_measure.NO_MEASURED_INPUT_REASON,
    )


def _measure_delivery(
    pointer: Mapping[str, Any],
    run_id: str,
    head: str,
    tree: str,
    stored: Sequence[Mapping[str, Any]] | None = None,
    *,
    promoted: bool = False,
    request: Mapping[str, Any] | None = None,
) -> Any:
    """Measure current primary against the merge of one delivered run.

    A run that armed no command is unmeasurable and cannot land. A
    measurement that cannot be taken — no command, no base revision, or a base checkout
    that cannot be built — yields an unreadable measurement so the caller
    refuses the landing instead of inferring a verdict from nothing.

    The importer set follows the modules the run changed since dispatch, read
    in the candidate tree so it includes callers added on primary meanwhile.
    An already incorporated head is its own candidate; its base arm still runs
    at current primary, never at the dispatch revision.

    ``stored`` is the project's measurement history, read by the pass once for
    all its runs. A caller that names none — a coordinator's own hand landing,
    a group's combined candidate — measures from the record this project's
    earlier landings left behind, so its first population arm is priced the
    same way the pass prices one. Only a project whose landings have left no
    rate keeps the floor.
    """
    if not stored:
        stored = measurement_history.stored(str(pointer.get("project") or ""))
    command = _landing_command(pointer)
    if not command:
        measured = landing_measure.Measurement(
            command="",
            suite={},
            population={},
            unreadable=(
                f"{landing_measure.REASON_ARMED_NO_SUITE_COMMAND}; "
                "configure one before landing"
            ),
            head=head,
            project=str(pointer.get("project") or ""),
        )
        _record_suite_evidence(run_id, measured, promoted=promoted)
        return measured
    base_sha = str(pointer.get("base_sha") or "").strip()
    project = str(pointer.get("project") or "")
    repo = Path(str(pointer.get("repo") or tree or ""))
    if not base_sha or not repo.is_dir():
        return landing_measure.Measurement(
            command=command,
            suite={},
            population={},
            unreadable=landing_measure.REASON_NO_BASE_REVISION,
            head=head,
            project=project,
        )
    config = request["config"] if request is not None else _measure_config(pointer)
    timeout = (
        landing_measure.measure_timeout(config)
        if request is not None
        else _measure_timeout(pointer)
    )
    logs = runs.run_dir(run_id) / "landing-measure"
    # A run's own gate declaration raises this run's floor and may name the
    # partition its arms are compared on; every other run keeps the project's
    # bound, because the declaration lives on this run's pointer and nowhere
    # else.
    from reckon.crew.promotion_records import (
        declared_gate_seconds,
        gate_declaration,
    )

    declaration = gate_declaration(pointer)
    declared_duration = declared_gate_seconds(pointer)
    declared_partition = declaration.get("partition") or ""
    declared_long_partition = declaration.get("long_partition") or ""
    if request is not None:
        logs = Path(str(request["logs_dir"]))
    elif promoted:
        logs = logs / "promoted"
    primary = (
        str(request["primary"]) if request is not None else _primary_revision(pointer)
    )
    if not primary:
        measured = landing_measure.Measurement(
            command=command,
            suite={},
            population={},
            unreadable="the primary revision could not be read",
            head=head,
            project=project,
        )
        _record_suite_evidence(run_id, measured, promoted=promoted)
        return measured
    try:
        changed = landing_measure.delivered_paths(repo, base_sha, head, primary=primary)
        if landing_measure.changes_no_measured_input(changed, tree):
            # The delivery is confined to documentation, so the base and head
            # arms could only run one suite twice over an unchanged product. It
            # lands without a suite pair, and the record names why.
            measured = _no_measured_input_delivery(
                repo, head, primary, command, project
            )
            if request is None:
                _record_suite_evidence(run_id, measured, promoted=promoted)
            return measured
        # Only the checkout is inside this except: an error raised by the
        # measurement itself is a different failure and is reported as one.
        partitioned = landing_measure.measures_on_partition(config) or bool(
            str(declared_partition or "").strip()
        )
        with ExitStack() as stack:
            measured_head, measured_tree = head, Path(tree)
            if primary != head:
                if not promoted and _landed_elsewhere(pointer, run_id):
                    raise _LandedElsewhereError
                measured_head, measured_tree = stack.enter_context(
                    landing_measure.candidate_checkout(
                        repo,
                        primary,
                        head,
                        timeout,
                        **_tests_only_checkout(config),
                    )
                )
            elif request is not None:
                measured_tree = stack.enter_context(
                    landing_measure.base_checkout(
                        repo,
                        head,
                        timeout,
                        **_tests_only_checkout(config),
                    )
                )
            if not promoted and _landed_elsewhere(pointer, run_id):
                raise _LandedElsewhereError
            base_tree = stack.enter_context(
                landing_measure.base_tree_for_measure(
                    repo,
                    primary,
                    timeout,
                    partitioned=partitioned,
                    name=Path(logs) / "base-arm",
                )
            )
            if not promoted and _landed_elsewhere(pointer, run_id):
                raise _LandedElsewhereError
            try:
                from reckon.crew import delivery_scope

                derived = delivery_scope.derive(
                    pointer,
                    changed=changed,
                    tree=measured_tree,
                    revision=measured_head,
                )
                population_files = (
                    landing_measure.importer_population(changed, measured_tree)
                    if partitioned
                    else None
                )
                if partitioned:
                    # Every arm builds its own tree on the node that runs
                    # it, so the landing releases both checkouts before
                    # submitting them and the arms hold no node-local disk
                    # while they wait. An in-place measurement runs in these
                    # trees and keeps them until its arms have read them.
                    measured_tree = Path(logs) / "head-arm"
                    stack.close()
                measured = landing_measure.measure_run(
                    command=command,
                    tree=measured_tree,
                    base_sha=primary,
                    head_sha=measured_head,
                    base_tree=base_tree,
                    logs_dir=logs,
                    delivery_base_sha=base_sha,
                    test_files=derived["test_files"],
                    timeout=timeout,
                    stored=stored,
                    project=project,
                    changed=changed,
                    config=config,
                    population_files=population_files,
                    repo=repo,
                    declared_duration=declared_duration,
                    declared_partition=declared_partition,
                    declared_long_partition=declared_long_partition,
                    done_when=str(runs.node_field(pointer, "done_when") or ""),
                    previous=_measurement_record(run_id),
                    attempt_note=_attempt_note(Path(logs)) if request else None,
                )
                measured = replace(
                    measured,
                    head=head,
                    scope=derived,
                    population={
                        **measured.population,
                        "main_sha": primary,
                        "candidate_sha": measured_head,
                    },
                )
            except landing_measure.OfflineDependencyUnavailableError:
                # A build that could not fetch what its lock names took no
                # verdict. It is a ValueError as its base class, so it would
                # otherwise be reported as an unreadable measurement's own
                # error; the handler below records it as unmeasured.
                raise
            except (OSError, ValueError) as exc:
                # A checkout that could not be built is entered above this
                # handler, so only a measurement's own error is reported as
                # one.
                measured = landing_measure.Measurement(
                    command=command,
                    suite={},
                    population={},
                    unreadable=(f"the measurement raised {type(exc).__name__}: {exc}"),
                    head=head,
                    project=project,
                )
    except landing_measure.OfflineDependencyUnavailableError as exc:
        # The tree could not be given an environment because the host's cache
        # does not hold the package or git revision its lock names. Nothing
        # about the delivery was read, so it is recorded as unmeasured rather
        # than refused.
        measured = landing_measure.Measurement(
            command=command,
            suite={},
            population={},
            unmeasured=str(exc),
            head=head,
            project=project,
        )
    except landing_measure.BaseCheckoutError as exc:
        measured = landing_measure.Measurement(
            command=command,
            suite={},
            population={},
            unreadable=f"the base checkout could not be built: {exc}",
            head=head,
            project=project,
        )
    if request is None:
        _record_suite_evidence(run_id, measured, promoted=promoted)
    return measured


def measure_a_coordinator_landing(
    run_id: str, pointer: Mapping[str, Any] | None = None
) -> landing_measure.Measurement | None:
    """Measure a landing a coordinator asks for over the lander's own population.

    The landing pass compares the base and head of the tests that import what a
    delivery changed before the delivery is published. A coordinator's
    ``complete --land`` skipped that comparison: it read the run's own gate
    evidence, which covers the node's own test files and nothing that imports
    what they changed, and merged a head that had reddened an importer test
    nobody re-ran. The same base-and-head measurement is taken here, so a head
    that adds a failure outside the gate the coordinator cited is refused naming
    the id, exactly as the pass would have refused it.

    A measurement already standing for this head and primary is reused rather
    than taken twice: a pass that measured the delivery and left it as an
    obligation, and the coordinator who lands it from the command line, read one
    answer. A run that armed no suite command has nothing for the pass to
    measure either, and reads as ``None`` — the coordinator's own gate evidence
    stays the only guard for an unarmed run, rather than this refusing a landing
    the run's own record never armed.

    The measurement is recorded beside the run's gate evidence in the run's own
    directory, so a later reader sees both what the coordinator checked and what
    the population found.

    A head or tree that cannot be read returns a measurement carrying its
    ``unreadable`` reason rather than an empty one, so the caller refuses a
    landing it could not measure instead of reading the absent reading as a
    clean result.
    """
    pointer = _pointer_or_read(run_id, pointer)
    command = _landing_command(pointer)
    if not command:
        return None
    head, tree = recovery._review_head_and_tree(pointer)
    project = str(pointer.get("project") or "")

    def unreadable(reason: str) -> landing_measure.Measurement:
        return landing_measure.Measurement(
            command=command,
            suite={},
            population={},
            unreadable=reason,
            head=head,
            project=project,
        )

    if not head:
        return unreadable("the run records no reviewed head to measure")
    primary = _primary_revision(pointer)
    stored = _stored_measurement(run_id, head, command, primary, pointer)
    if stored is not None:
        return stored
    if tree is None or not Path(tree).is_dir():
        return unreadable("the run's worktree holds no tree to measure")
    try:
        return _measure_delivery(pointer, run_id, head, str(tree))
    except _LandedElsewhereError:
        return None


def run_measurement_request(path: Path) -> None:
    """Run the comparisons inside their scheduler allocation, never the fleet."""
    from reckon._store import write_json_atomically

    request = json.loads(path.read_text(encoding="utf-8"))
    # The outer job owns the allocation. Its arms run there rather than
    # submitting further scheduler jobs and waiting for a second allocation.
    config = dict(request["config"])
    config["landing"] = {**config.get("landing", {}), "measure_partition": ""}
    request["config"] = config
    os.environ["PYTHONPATH"] = "."
    measured = _measure_delivery(
        request["pointer"],
        request["run_id"],
        request["head"],
        request["pointer"]["repo"],
        request["stored"],
        promoted=True,
        request=request,
    )
    write_json_atomically(
        path.parent / "result.json", replace(measured, execution="slurm").as_dict()
    )


def _scheduled_measurement(
    pointer: Mapping[str, Any],
    run_id: str,
    head: str,
    primary: str,
    stored: Sequence[Mapping[str, Any]],
    active: set[str],
) -> landing_measure.Measurement | None:
    """Adopt a persisted job, or submit once when the configured width allows."""
    from reckon._store import write_json_atomically

    job = pointer.get("landing_measurement_job")
    if isinstance(job, Mapping) and job.get("status") in {"pending", "complete"}:
        try:
            measured = landing_measure.read_measurement_job(job)
        except landing_measure.MeasurementJobError:
            raise
        except (OSError, ValueError, subprocess.TimeoutExpired):
            # An unavailable scheduler says nothing about job completion.
            # Keep its slot occupied and try the observation on a later pass.
            return None
        if measured is None:
            return None
        active.discard(run_id)
        runs._mutate_pointer(
            run_id,
            lambda record: {
                **record,
                "landing_measurement_job": {**job, "status": "complete"},
            },
        )
        if (
            job["head"] == head
            and job["command"] == _landing_command(pointer)
            and (
                job["primary"] == primary
                or _moved_primary_keeps_the_measurement(
                    pointer, job["primary"], primary
                )
            )
        ):
            _record_suite_evidence(run_id, measured)
            return measured
        # A finished job for another head still releases its slot, but cannot
        # stand as evidence about the delivery now being judged.
    config = _measure_config(pointer)
    if len(active) >= landing_measure.measurement_width(config):
        return None
    directory = runs.run_dir(run_id) / "landing-measure" / uuid.uuid4().hex
    directory.mkdir(parents=True, exist_ok=True)
    request_path = directory / "request.json"
    request = {
        "run_id": run_id,
        "head": head,
        "primary": primary,
        "pointer": dict(pointer),
        "stored": list(stored),
        "config": dict(config),
        "logs_dir": str(directory),
    }
    write_json_atomically(request_path, request)
    # Four comparison arms plus isolated repeats share one bounded job. The
    # stored arm rates widen its bound when previous populations took longer.
    elapsed = max(
        (
            sum(
                float(arm.get("elapsed_seconds") or 0)
                for _section, arm in landing_measure._arm_records(record)
            )
            for record in stored
        ),
        default=0,
    )
    bound = max(_measure_timeout(pointer) * 10, elapsed * 2)
    job = landing_measure.submit_measurement(request_path, config=config, bound=bound)
    runs._mutate_pointer(
        run_id, lambda record: {**record, "landing_measurement_job": job}
    )
    active.add(run_id)
    return None


def _promoted_candidate(
    pointer: Mapping[str, Any], run_id: str, head: str, tree: str
) -> str:
    """Measure publication after completion has committed its records."""
    from reckon.crew import merge

    primary = _primary_revision(pointer)
    command = _landing_command(pointer)
    measured = _stored_measurement(run_id, head, command, primary, pointer)
    if measured is not None:
        candidate = merge.build_merge_commit(
            Path(str(pointer.get("repo") or tree)),
            primary,
            head,
            "merge: integrate the measured delivery",
            "Combine the reviewed delivery with publication records that leave "
            "the measured product unchanged.",
        )
        _record_suite_evidence(
            run_id,
            replace(
                measured,
                population={
                    **measured.population,
                    "main_sha": primary,
                    "candidate_sha": candidate,
                },
            ),
            promoted=True,
        )
        return candidate
    # The configured runner submits the fresh pair to the measurement
    # partition. A moved product needs evidence, not a coordinator command.
    measured = _measure_delivery(pointer, run_id, head, tree, promoted=True)
    refusal = _measure_guard(measured)
    if refusal:
        raise CrewError(refusal)
    return str(measured.population["candidate_sha"])


def _unarmed_landing_refusal(run_id: str, head: str = "") -> tuple[str, str]:
    """The refusal a run in a project that arms no suite leaves to its coordinator.

    The pass measures an armed suite pair before it lands, so a project with no
    armed command has nothing for it to measure. The run's own gate evidence is
    the whole evidence, and one completion naming that gate lands it, so the
    refusal states that command with the run id rather than asking for a suite
    command the project does not have. It keeps the measurement-unreadable
    wording, because that is what the pass found: no pair it could read. The
    command is composed by the single owner of the completion verb's options,
    carrying the run's head commit, so the offer states what the verb requires.
    """
    from reckon.crew import recovery_classification

    commits = [head] if str(head or "").strip() else []
    command = recovery_classification._completion_command(
        run_id, gate="passed", commits=commits, land=True
    )
    guard = (
        f"landing measure unreadable: {landing_measure.REASON_ARMED_NO_SUITE_COMMAND}"
        f"; the project arms no suite, so the run lands on its own gate: run `{command}`"
    )
    return guard, command


def _measure_guard(measured: Any) -> str:
    """The refusal a measurement states, or "" when the run may land."""
    if measured is None:
        return f"{landing_measure.UNREADABLE_GUARD_PREFIX}the run has no population measurement"
    unmeasured = str(getattr(measured, "unmeasured", "") or "")
    if unmeasured:
        # The arm never reached the code, so the measurement took no verdict.
        # It is owed to a coordinator who can supply what the build lacked,
        # not charged to the delivery as a gate it failed.
        return f"{landing_measure.UNMEASURED_GUARD_PREFIX}{unmeasured}"
    if measured.unreadable:
        refusal = str(measured.unreadable)
        if refusal.startswith("could not start"):
            # The command never started in the landing tree, so nothing was
            # measured. The guard names the command and the launcher's own
            # line, and tells the coordinator the command must be made
            # runnable from the repository rather than sending them, or the
            # worker, to repair a delivery that never ran.
            return (
                f"{landing_measure.UNMEASURED_GUARD_PREFIX}"
                f"{landing_measure.REASON_GATE_COULD_NOT_START}: {refusal}; the "
                f"command {shlex.quote(str(measured.command))} must be made "
                "runnable from the repository, for example by declaring one "
                "with `reckon crew declare-gate`"
            )
        return f"{landing_measure.UNREADABLE_GUARD_PREFIX}{refusal}"
    if not measured.real:
        return ""
    details = []
    for test_id in measured.real:
        results = measured.isolated.get(test_id) or {"base": [], "head": []}
        delivery = measured.delivery_base_isolated.get(test_id)
        at_delivery = (
            f", {sum(delivery)}/{len(delivery)} at the delivery's base"
            if delivery
            else ""
        )
        details.append(
            f"{test_id} failed {sum(results['head'])}/{len(results['head'])} at head "
            f"and {sum(results['base'])}/{len(results['base'])} at base{at_delivery}"
        )
    logs = [
        str(arm["log_path"])
        for pair in (measured.suite, measured.population)
        for name in ("base", "head")
        if isinstance(arm := pair.get(name), Mapping) and arm.get("log_path")
    ]
    inherited = [
        f"{test_id} at {revision}"
        for test_id, revision in measured.inherited_failure_ids.items()
    ]
    inherited_note = "; the primary's own: " + ", ".join(inherited) if inherited else ""
    return (
        "added suite regression: "
        + "; ".join(details)
        + inherited_note
        + ("; logs: " + ", ".join(logs) if logs else "")
    )


#: The guard a run's own evidence raises when its suite is red or unreadable.
#: Every arm below states it, because a coordinator reads one guard per run and
#: the one thing they share is that the run's own gate did not come back clean.
RED_SUITE_GUARD = "red-suite"


def _canonical_test_ids(values: Any) -> set[str]:
    """The test ids a suite arm lists, in the spelling every comparison uses."""
    from reckon.crew import review as review_module

    if not isinstance(values, list):
        return set()
    return {
        review_module.canonical_node_id(str(test_id).strip())
        for test_id in values
        if str(test_id).strip()
    }


def _plain_int(value: Any) -> int | None:
    """A recorded integer as an int, or None when the field holds anything else.

    ``True`` is an ``int`` in Python, so a boolean written where a status
    belongs would read as 1 and pass a check that only tested the type.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _after_suite_arm(after: Any) -> tuple[Mapping[str, Any] | None, str]:
    """The run's head suite observation, and why it cannot be read when it cannot.

    A head arm that is absent, that does not declare its run complete, or that
    records no exit status states no gate result at all, so it is no evidence
    rather than clean evidence.

    Which values are observations at all is asked of the check's own reader, so
    a pair the check accepts is a pair this guard reads: while each kept its own
    test, the two judged the same bytes and reached opposite verdicts.
    """
    observation = reports.suite_observation(after)
    if observation is None:
        return None, (
            f"{RED_SUITE_GUARD}: the manifest records no after_suite observation "
            "of the delivered head, so the run states no gate result"
        )
    if observation.get("completed") is not True:
        return None, (
            f"{RED_SUITE_GUARD}: the manifest's after_suite does not declare "
            f"completed: true (it records {observation.get('completed')!r}), so its "
            "list of failures is not the set it measured"
        )
    exit_status = observation.get("exit_status")
    if _plain_int(exit_status) is None:
        return None, (
            f"{RED_SUITE_GUARD}: the manifest's after_suite records no "
            "exit_status, so the run states no gate result"
        )
    return observation, ""


def _baseline_suite_arm(baseline: Any) -> tuple[Mapping[str, Any] | None, str]:
    """The run's base suite observation, and why it cannot be read when it cannot.

    The pair is judged by the failures the head arm adds to the base arm's, so
    an arm that is absent, or that does not declare its run complete, states no
    baseline to compare the head against: without it there is no evidence the
    head added nothing, and a red base would read as a clean run.
    """
    observation = reports.suite_observation(baseline)
    if observation is None or observation.get("completed") is not True:
        return None, (
            f"{RED_SUITE_GUARD}: the manifest records no completed baseline "
            "observation, so the run states no baseline to compare its head against"
        )
    return observation, ""


def _after_suite_added_guard(
    after: Mapping[str, Any], baseline: Mapping[str, Any] | None
) -> str:
    """The refusal a failure id the baseline does not name raises, or ""."""
    added = _canonical_test_ids(after.get("failure_ids")) - _canonical_test_ids(
        baseline.get("failure_ids") if isinstance(baseline, Mapping) else None
    )
    if not added:
        return ""
    return (
        f"{RED_SUITE_GUARD}: the manifest's after_suite names failures its "
        "baseline_suite does not: " + ", ".join(sorted(added))
    )


def _suite_arms(pointer: Mapping[str, Any]) -> Mapping[str, Any]:
    """The suite arms a delivered manifest records, read once for both readers.

    The refusal reads these arms and the refusal's stamp digests them, so one
    pass reads the manifest once: two reads could see two versions of a file a
    coordinator is rewriting, and the refusal would then be stamped with
    evidence it was not judged on. An arm recorded as anything other than a
    mapping is kept here so that rewriting it releases the refusal.

    A manifest recording neither arm states nothing: a run whose node armed no
    suite pair has only the landing pass's own measurement to speak for it, and
    promotion already refuses a gate it cannot read.
    """
    from reckon.crew.promotion_checks import _fresh_manifest

    if not str(pointer.get("suite_command") or "").strip():
        # A project that arms no suite has no pair for the manifest's arms to
        # describe, so a note recording that the suite was not armed is not
        # evidence a pair is missing. The run lands on its own gate.
        return {}
    manifest = _fresh_manifest(pointer)
    if manifest is None:
        return {}
    arms: dict[str, Any] = {}
    for name in ("baseline_suite", "after_suite"):
        value = manifest.get(name)
        if value is None:
            continue
        observation, _missing = reports.prose_suite_arm(
            value,
            name=name,
            manifest_path=pointer.get("manifest_path"),
        )
        arms[name] = observation if observation is not None else value
    return arms


def _manifest_suite_guard(arms: Mapping[str, Any]) -> str:
    """The refusal a run's own recorded suite pair raises, or "" when it is clean.

    The delivered manifest states the gate the worker ran at its base and at its
    head, and that record is the run's own account of whether the suite came
    back clean. A primary branch that is already red makes both arms exit
    nonzero, so the pair is judged by what the head arm adds to the base arm's
    failures rather than by either exit status. An arm that cannot be read, a
    head that adds a failure the base does not name, and a pair with no
    completed baseline each leave the run to its coordinator instead of
    promoting it.
    """
    if not arms:
        return ""
    after, unreadable = _after_suite_arm(arms.get("after_suite"))
    if unreadable:
        return unreadable
    baseline, unreadable = _baseline_suite_arm(arms.get("baseline_suite"))
    if unreadable:
        return unreadable
    return _after_suite_added_guard(after or {}, baseline)


def _review_added_failure_guard(review: Mapping[str, Any] | None) -> str:
    """The refusal a review's own suite comparison raises, or "".

    A review that measured failures its base did not is saying the delivered
    head is red, however its scores read.
    """
    if not isinstance(review, Mapping):
        return ""
    count = _plain_int(review.get("added_failure_count"))
    if count is None or count <= 0:
        return ""
    ids = review.get("added_failure_ids")
    named = (
        ": " + ", ".join(str(test_id) for test_id in ids)
        if isinstance(ids, list) and ids
        else ""
    )
    return (
        f"{RED_SUITE_GUARD}: the run's review records added_failure_count "
        f"{count}{named}, so the review measured failures its base did not"
    )


def _undisposed_finding_guard(review: Mapping[str, Any] | None) -> str:
    """The refusal a finding nobody has answered raises, or "".

    Only a finding that withholds the landing refuses it: one that declares the
    blocking severity, and one that declares nothing at all, since an unreadable
    severity is a judgement the reviewer left unstated. A finding the reviewer
    declared non-blocking is carried forward unjudged — the landing records it
    as deferred once the run lands, and it stays open work from there — so it
    does not hold the run.

    The split is the deferral writer's, not a second reading of the severities:
    :func:`reckon.crew.findings.undisposed_finding_indexes` names both halves, so
    the guard admits exactly the findings that writer records and refuses the
    rest, and the index the refusal prints is the index the writer keys against.
    """
    from reckon.crew import findings as findings_module
    from reckon.crew import review as review_module

    if not isinstance(review, Mapping):
        return ""
    findings = findings_module._record_findings(review)
    open_rows: list[str] = []
    for index in findings_module.undisposed_finding_indexes(
        review, holding_landing=True
    ):
        finding = findings[index]
        severity = review_module.declared_severity(finding)
        path = str(finding.get("path") or "").strip()
        line = str(finding.get("line") or "").strip()
        anchor = f"{path}:{line}" if path and line else path or f"finding {index}"
        open_rows.append(f"{anchor} ({severity or 'unstated severity'})")
    if not open_rows:
        return ""
    return (
        f"{RED_SUITE_GUARD}: the run's review carries blocking findings with no "
        "disposition: " + "; ".join(open_rows)
    )


def _red_suite_guard(
    arms: Mapping[str, Any],
    review: Mapping[str, Any] | None,
    documentation_only: bool = False,
) -> str:
    """The refusal the run's own evidence raises, or "" when it may be judged.

    A delivery that changes only documentation lands without a suite delta, so
    the arms its manifest carries are not read for it: they describe a pair
    that could only run one suite twice over an unchanged product. The review's
    own verdicts are still judged, because they say what a reader concluded
    rather than what the manifest recorded.
    """
    return (
        ("" if documentation_only else _manifest_suite_guard(arms))
        or _review_added_failure_guard(review)
        or _undisposed_finding_guard(review)
    )


def _suite_evidence_stamp(review_stamp: str, arms: Mapping[str, Any]) -> str:
    """Extend a review stamp with the suite arms a refusal was judged on.

    A refusal holds while the record that made it is unchanged, and the suite
    arms live in the manifest rather than the review. Without them in the
    stamp, a coordinator who records the missing observation would leave the
    refusal standing over evidence that had already moved.
    """
    if not arms:
        return review_stamp
    from reckon.crew.plan_review import _digest

    return review_stamp + ":" + _digest(dict(arms))


def _landing_beat(pointer: Mapping[str, Any], run_id: str) -> str:
    """Tick the landed node's section through the ops a coordinator uses.

    Returns "" when the beat was recorded or the run names no plan section, and
    the refusal otherwise. The evidence anchor is the node's own fragment path,
    so a reader follows the closing comment to the record the worker wrote.

    The declaration closes only with the section's last landing. A landing that
    arrives while another node of the section is queued, waiting for its
    upstream, working, or delivered and unlanded records itself and its
    evidence and leaves the declaration as it was, so the sibling's request
    still reads as live work rather than as a dispatch of a finished section.
    A partial-delivery comment the coordinator recorded for this run is the same
    statement about the section, so it also keeps the declaration open.
    """
    node = pointer.get("node") if isinstance(pointer.get("node"), Mapping) else {}
    plan = str(node.get("plan") or "").strip()
    # A pointer may spell its section with a section sign or as its record id;
    # the plan's declarations and comment anchors are keyed by the record id.
    from reckon._plan_html import section_close_comment_id, section_record_id

    section = section_record_id(node.get("section") or "")
    project = str(pointer.get("project") or "").strip()
    repo = str(pointer.get("repo") or "").strip()
    if not (plan and section and project and repo):
        return ""
    from datetime import UTC, datetime
    from html import escape

    from reckon import _store
    from reckon.crew import pending_landing
    from reckon.mcp_edit_plan import _edit_plan_tool

    node_id = str(node.get("id") or "")
    _state, version = _store.read_plan(project, plan, repo)
    # Read the section's open nodes after the plan, so a sibling dispatched
    # while this landing was reading is still seen: the declaration is written
    # from these two reads, and a sibling that arrived between them must keep
    # the section open rather than being declared away.
    outstanding = pending_landing.nodes_awaiting_landing(
        project, plan, section, node_id=node_id, run_id=run_id
    )
    # The coordinator's partial-delivery record outranks this run's own landing:
    # it says the section is not finished, so the landing records itself and
    # leaves the declaration as it was.
    from reckon.crew.section_obligations import section_carries_partial_delivery

    keep_open = bool(outstanding) or section_carries_partial_delivery(
        _state, section, run_id
    )
    anchor = node_id or run_id
    record_href = f"/{project}/evidence/archive/{plan}-landed.html#{anchor}"
    if outstanding:
        # The section's last landing declares it, not its first: a sibling still
        # queued, waiting for its upstream, working or delivered and unlanded is
        # work this section still owes, and closing it here would make that
        # sibling's request read as a dispatch of finished work.
        waiting = ", ".join(escape(name) for name in outstanding)
        body = (
            f"<p>Landed {escape(run_id)} on the measured suite pair; the section "
            f"stays implementable for {len(outstanding)} other node(s) still to "
            f'land: {waiting}. <a href="{record_href}">evidence</a></p>'
        )
        comment_id = f"c-landed-{run_id}"
    else:
        body = (
            f"<p>Landed {escape(run_id)} on the measured suite pair; "
            f'<a href="{record_href}">evidence</a></p>'
        )
        # A run the coordinator recorded as a partial delivery lands without
        # closing, so its comment is a landing rather than a close.
        comment_id = (
            f"c-landed-{run_id}"
            if keep_open
            else section_close_comment_id(_state, section, run_id)
        )
    ops = [
        {
            "op": "append_evidence",
            "plan": plan,
            "anchor": anchor,
            "title": f"{section} landed",
            "body": f"<p>Run <code>{escape(run_id)}</code> landed after the landing "
            "pass measured its suite at base and head.</p>",
        },
        *(
            []
            if keep_open
            else [
                {
                    "op": "set",
                    "path": f"section_declarations.{section}",
                    "value": "done",
                }
            ]
        ),
        {
            "op": "append",
            "target": "comments",
            "section": section,
            "item": {
                "id": comment_id,
                "who": "reckon-build",
                "when": datetime.now(UTC).isoformat(),
                "body": body,
            },
        },
    ]
    try:
        result = _edit_plan_tool(
            project,
            plan,
            expected_version=version,
            ops=ops,
            checkout_path=repo,
        )
    except (OSError, ValueError) as exc:
        return f"landing beat refused: {type(exc).__name__}: {exc}"
    if not result.get("ok"):
        detail = str(result.get("detail") or result.get("message") or "").strip()
        refusal = f"landing beat refused: {result.get('error') or 'unknown refusal'}"
        return f"{refusal}: {detail}" if detail else refusal
    return ""


#: Why the land step waives the implementation fraction move. The pass ticks the
#: run's section done in ``_landing_beat``, and only after the merge this step
#: makes, so at the moment the step completes the fraction has not moved yet
#: and ``crew complete`` refuses a passing implement run without this. Recorded
#: on the ledger row of every run the pass lands.
LANDING_BEAT_REASON = (
    "the admission landing pass advances the run's plan section in its landing "
    "beat, after this merge; the impl has not moved at the moment of completion"
)


def _crew_step(*arguments: str) -> list[str]:
    """Run one crew operation through the bounded fleet subprocess."""
    from reckon.nested_launch import shim_directory

    return [
        str(shim_directory() / "srun"),
        "--overlap",
        "--ntasks=1",
        sys.executable,
        "-c",
        "from reckon.cli import main; main()",
        "crew",
        *arguments,
    ]


def _land_command(run_id: str) -> list[str]:
    """Complete the run before measuring and publishing its final candidate.

    The completion the pass makes is the one the run's coordinator asked for, so
    a suite-delta waiver given with the original completion is carried into it.
    Without the reason, the second reading of the delta refuses on the pair the
    waiver already covered, and the waiver was given precisely because that pair
    cannot be produced or compared.
    """
    record = _measurement_record(run_id) or {}
    candidate = str((record.get("population") or {}).get("candidate_sha") or "")
    from reckon.crew import review as review_module

    waiver = review_module.recorded_suite_delta_waiver(run_id)
    return _crew_step(
        "complete",
        "--run",
        run_id,
        "--gate",
        "passed",
        *[
            token
            for revision in _delivered_revisions(run_id)
            for token in ("--commit", revision)
        ],
        "--candidate",
        candidate,
        *(("--waive-suite-delta", waiver) if waiver else ()),
        "--no-impl-change",
        LANDING_BEAT_REASON,
        "--land",
    )


def _delivered_revisions(run_id: str) -> tuple[str, ...]:
    """The revisions this run's manifest delivers, as the pass reads them.

    Read through the reader the pass used, because the two must agree on what a
    delivered run delivered: a land step that read the entries again would be a
    second reader, and a second reader is a second answer. Every entry the
    reader can place becomes a presented revision, so the promotion's boundary
    check covers the run's whole delivery and not only its tip.
    """
    try:
        pointer = runs.read_pointer(run_id)
    except (OSError, ValueError, CrewError):
        return ()
    classified = recovery.classify_pointer(pointer)
    revisions: list[str] = []
    for entry in classified.get("manifest_commits") or ():
        revision = _delivered_revision([entry])
        if revision and revision not in revisions:
            revisions.append(revision)
    return tuple(revisions)


def _land_timeout(run_id: str) -> float:
    """The wall-clock bound of one land step, from the run's own project config.

    The step runs the run's promotion gate inside the fleet allocation, so it
    is bounded by the same flight setting that bounds a measurement. A run whose
    pointer cannot be read is bounded by the default rather than left unbounded:
    a step with no bound is the stall the bound exists to prevent.
    """
    try:
        pointer = runs.read_pointer(run_id)
    except (OSError, ValueError, CrewError):
        return landing_measure.DEFAULT_MEASURE_TIMEOUT_SECONDS
    return _measure_timeout(pointer)


def _verified_measurement(
    run_id: str, candidate: str = ""
) -> landing_measure.Measurement:
    """Verify the measured delivery and primary before promotion can write."""
    from reckon.crew import merge

    record = _measurement_record(run_id)
    measured = landing_measure.Measurement.from_dict(record) if record else None
    guard = _measure_guard(measured)
    if guard:
        raise CrewError(guard)
    if not measured.population.get("candidate_sha") or not measured.population.get(
        "main_sha"
    ):
        raise CrewError("landing measure unreadable: no measured merge candidate")
    pointer = runs.read_pointer(run_id)
    repo = Path(str(pointer.get("repo") or ""))
    head, _tree = recovery._review_head_and_tree(pointer)
    if not recovery.same_revision(head, measured.head):
        raise CrewError("the measured delivery head changed before landing")
    measured_main = str(measured.population["main_sha"])
    primary = _primary_revision(pointer)
    moved = primary != measured_main
    if moved and not _moved_primary_keeps_the_measurement(
        pointer, measured_main, primary
    ):
        conflicts = _merge_conflicts(
            {**pointer, "merge_primary_revision": primary}, head
        )
        if conflicts:
            from reckon.crew.recovery_repair_dispatch import dispatch_merge_repair

            dispatch_merge_repair(pointer, head=head, primary=primary, paths=conflicts)
            raise CrewError("merge-conflict: " + ", ".join(conflicts))
        measured = _measure_delivery(pointer, run_id, head, _tree)
        guard = _measure_guard(measured)
        if guard:
            raise CrewError(guard)
        measured_main = str(measured.population["main_sha"])
        primary = _primary_revision(pointer)
        if primary != measured_main:
            raise CrewError("the primary moved again during the refreshed measurement")
        moved, candidate = False, ""
    if (
        candidate
        and merge._rev_parse(repo, candidate) != measured.population["candidate_sha"]
    ):
        raise CrewError("the supplied candidate differs from the measured candidate")
    # The measured candidate is the merge of the measured primary and this
    # head. When the primary moved under a measurement that still stands, the
    # merge the landing will produce is built onto the current primary instead,
    # and that is the merge the change markers are judged against: what a
    # docs-only move cannot do is change the product, and that claim is only
    # worth making if the merge onto the new primary is read.
    with contextlib.ExitStack() as stack:
        objects = None
        if moved:
            # The merge is built in a scratch store, so a head that fails this
            # check leaves the repository untouched; the store outlives the
            # marker read that judges the merged tree it holds.
            objects = stack.enter_context(merge.scratch_object_store(repo))
            merged_tree, conflicts = merge._merge_tree(
                repo, primary, head, objects=objects
            )
            if merge.refusing_conflicts(conflicts):
                from reckon.crew.recovery_repair_dispatch import dispatch_merge_repair

                dispatch_merge_repair(
                    pointer,
                    head=head,
                    primary=primary,
                    paths=merge.refusing_conflicts(conflicts),
                )
                raise CrewError(
                    "the head no longer merges cleanly onto the primary: "
                    + ", ".join(merge.refusing_conflicts(conflicts))
                )
            judged_base, judged_revision = primary, merged_tree
        else:
            judged_base = measured_main
            judged_revision = str(measured.population["candidate_sha"])
        markers = merge.change_markers(repo, judged_base, head)
        dropped = merge.surviving_change_refusals(
            repo, judged_revision, markers, objects=objects
        )
    if dropped:
        raise CrewError(
            "the measured merge dropped the reviewed change: " + "; ".join(dropped)
        )
    return measured


def _land(run_id: str) -> tuple[bool, str]:
    """Hand the measured delivery to completion, which owns publication."""
    from reckon.crew.promotion_requests import PENDING, request_promotion
    from reckon.crew_run_commands import crew_complete

    command = _land_command(run_id)
    with crew_complete.make_context(
        "complete", command[command.index("complete") + 1 :]
    ) as context:
        receipt = request_promotion(run_id, kind="command", options=context.params)
    if receipt.get("phase") in PENDING:
        return True, "promotion-requested"
    return False, str(receipt.get("error") or "promotion already settled")


def _run_land_command(
    command: list[str], environment: Mapping[str, str], timeout: float
) -> tuple[bool, str]:
    """Read the crew operation's receipt, preserving refusal and timeout details."""
    try:
        finished = _run_srun(
            command,
            capture_output=True,
            text=True,
            check=False,
            env=environment,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, (
            f"the land step exceeded its {timeout:g} s bound and was stopped: "
            + " ".join(command)
        )
    output = (finished.stdout or "").strip()
    try:
        receipt = json.loads(output)
    except ValueError:
        receipt = {}
    if finished.returncode == 0 and receipt.get("ok") is True:
        return True, ""
    if isinstance(receipt, Mapping):
        steps = receipt.get("steps")
        if isinstance(steps, Mapping):
            for step in ("promote", "land", "release"):
                entry = steps.get(step)
                if isinstance(entry, Mapping) and entry.get("ok") is False:
                    return (
                        False,
                        f"{step}: {entry.get('error') or receipt.get('error') or 'refused'}",
                    )
        detail = receipt.get("error") or receipt.get("detail")
        if detail:
            return False, str(detail)
    return False, (
        finished.stderr or output or f"land exited {finished.returncode}"
    ).strip()


def _delivery_order(pointer: Mapping[str, Any]) -> tuple[int, str]:
    """Delivery order: the manifest write time, then the run id.

    The landing pass runs inside the admission loop, so a delivered run it
    cannot measure yet must not starve the ones delivered before it.
    """
    return (
        runs._manifest_mtime_ns(str(pointer.get("manifest_path") or "")),
        str(pointer.get("run_id") or ""),
    )


@operational_read
def land_once() -> dict[str, Any]:
    """Land each accepted delivery once and return obligations for refusals.

    Partitioned measurements are submitted without waiting, up to the
    configured in-flight width. Later passes adopt their persisted jobs and
    consume completed receipts. A delivery with reusable evidence can land in
    the same pass while those jobs remain pending. In-place measurements keep
    their single-measurement bound for callers outside the scheduler service.

    A head refused on an earlier pass is judged again as soon as the rule that
    refused it or the review it read has changed, so a run held by a rule since
    replaced does not stay held: the refusal is skipped only while the code
    stamp and the review record it judged are both unchanged. A refusal for an
    environmental failure — a measurement bound that was exceeded, or a base
    checkout that could not be built — is judged again on a doubling back-off
    with the code and the review unchanged, because neither would move while
    the host was merely busy. A manifest whose
    last commit entry names no revision is refused with that entry quoted and an
    obligation for the run's session, so the run is visible to a coordinator
    rather than dropped from the pass in silence. A delivered run missing a
    review it owes is recorded ``awaiting-review`` naming that tier and the
    review reflex's own state beside it, so waiting for a review is a verdict
    on the record rather than a run the pass never mentions. Every tier the run
    owes is read at its head, so a run that owes a figure review is not landed
    on its code review alone.

    The pass observes the docs tree once for every run it judges, through the
    same boundary an MCP read enters, and holds that observation for the whole
    pass so no run is judged from a different view than its neighbours. The
    pass reads no document the landing itself changes — it reads git, run
    records and stored reviews — so holding the boundary across a landing
    masks nothing.
    """
    from reckon.crew import pending_landing
    from reckon.crew.queue_admission import plan_read_scopes

    # A landing promoted but never merged is finished before new deliveries are
    # judged: its promotion already counts as landed everywhere else.
    lock = runs.crew_home() / "locks" / "landing-pass.lock"
    with ExitStack() as held:
        try:
            held.enter_context(exclusive_lock(lock, blocking=False))
        except LockHeld:
            return {"landed": [], "obligations": [], "deferred": [], "busy": True}
        finished = pending_landing.finish_pending_landings()
        with plan_read_scopes():
            result = _land_deliveries(
                settled_landings={
                    str(row.get("run_id") or "")
                    for row in finished
                    if row.get("status") in ("finished", "already-landed")
                }
            )
    if finished:
        result["interrupted_landings"] = finished
        named = {row["run_id"] for row in result["obligations"]}
        for row in finished:
            if (
                row.get("status")
                not in {
                    "merge-conflict",
                    "awaiting-merge-repair",
                    "repair-gate-refused",
                    "review-refused",
                    "record-obligation",
                    "group-refused",
                }
                or row["run_id"] in named
            ):
                continue
            result["obligations"].append(
                {
                    "run_id": row["run_id"],
                    "session": str(row.get("session") or ""),
                    "guard": str(
                        row.get("guard")
                        or row.get("error")
                        or f"merge conflict awaiting repair: {', '.join(row.get('paths') or ())}"
                    ),
                }
            )
            named.add(row["run_id"])
    return result


def _measurement_run_skip(pointer: Mapping[str, Any]) -> str:
    """Why the landing pass never takes this run, or "" for a run it may land.

    A measurement run replays a section that has already landed, so its head is
    a duplicate of work the primary branch carries and its ledger row says
    ``measured`` rather than landed. Nothing merges it, so the pass that selects
    landing candidates skips it before anything about its evidence is read: a
    judgement recorded against a measurement run would be an obligation on a
    delivery no coordinator may answer.
    """
    marker = pointer.get("measure_only")
    if not isinstance(marker, Mapping) and not str(marker or "").strip():
        return ""
    return "the run is a measurement run: it builds and gates, and it never lands"


def _still_stands_at_the_head_it_was_read_at(entry: tuple) -> bool:
    """Whether a grouping candidate has not moved since the pass read its head.

    The pass reads every live run's head and then forms the landing group from
    those readings. A resumed worktree can gain a commit between the two, and a
    group saved at a head its member no longer stands at is dissolved at that
    member on every pass, so the group keeps only members whose worktree still
    stands at the head it would land. A head that cannot be read is judged by
    the ordinary path rather than grouped on a guess.
    """
    pointer, head = entry[0], entry[3]
    try:
        current, _tree = recovery._review_head_and_tree(pointer)
    except (CrewError, OSError, ValueError):
        return False
    return bool(current) and recovery.same_revision(current, head)


def _queue_landing_groups(eligible: Sequence[tuple]) -> list[str]:
    """Queue compatible deliveries together after their ordinary eligibility checks."""
    from reckon.crew import merge
    from reckon.crew.promotion_requests import PENDING, request_promotion
    from reckon.crew_run_commands import crew_complete

    cohorts: dict[tuple[str, str], list[tuple]] = {}
    for entry in eligible:
        pointer = entry[0]
        if not pointer.get("suite_command") or pointer.get("landing_measurement_job"):
            continue
        # A run measured with its own declared command shares no command with
        # the cohort, so it is measured alone.
        if _landing_command(pointer) != str(pointer.get("suite_command") or "").strip():
            continue
        key = (str(pointer.get("repo") or ""), str(pointer.get("project") or ""))
        cohorts.setdefault(key, []).append(entry)
    queued = []
    for (repository, _project), entries in cohorts.items():
        if len(entries) < 2 or len({entry[3] for entry in entries}) < 2:
            continue
        repo = Path(repository)
        primary = _primary_revision(entries[0][0])
        candidate = primary
        compatible = []
        for entry in entries:
            if not _still_stands_at_the_head_it_was_read_at(entry):
                continue
            try:
                candidate = merge.build_merge_group(repo, candidate, [entry[3]])
            except merge.MergeConflictError:
                # Leave the conflicting delivery on the ordinary path. After
                # the compatible group lands, its own conflict repair names
                # the actual primary, never an unpublished synthetic parent.
                continue
            compatible.append(entry)
        if len(compatible) < 2:
            continue
        leader = compatible[0][1]
        members = []
        for pointer, run_id, _project, head, *_rest in compatible:
            command = _land_command(run_id)
            with crew_complete.make_context(
                "complete", command[command.index("complete") + 1 :]
            ) as context:
                options = {**context.params, "candidate": ""}
            members.append(
                {
                    "pointer": {**pointer, "landing_group": leader},
                    "head": head,
                    "options": options,
                }
            )
        receipt = request_promotion(
            leader, kind="landing-group", options={"members": members}
        )
        if (
            receipt.get("kind") != "landing-group"
            or receipt.get("phase") not in PENDING
        ):
            continue
        for member in members:
            run_id = str(member["pointer"]["run_id"])
            runs._mutate_pointer(
                run_id,
                lambda record, leader=leader: {
                    **record,
                    "landing_group": leader,
                    "promotion_status": "promotion-requested",
                },
            )
            queued.append(run_id)
    return queued


def measure_landing_group(group: dict[str, Any]) -> str:
    """Prove one combined candidate with the union of its members' own gates."""
    from reckon.crew import merge

    leader = next(iter(group["members"]))
    members = [
        group["members"][leader],
        *(
            member
            for run_id, member in sorted(group["members"].items())
            if run_id != leader
        ),
    ]
    pointer = members[0]["pointer"]
    repo = Path(str(pointer["repo"]))
    primary = _primary_revision(pointer)
    signature = {
        "primary": primary,
        "heads": [member["head"] for member in members],
        "commands": [member["pointer"].get("suite_command") for member in members],
        "code": _landing_code_stamp(),
    }
    refusal = group.get("refusal") or {}
    if refusal.get("signature") == signature:
        raise CrewError(str(refusal["guard"]))
    try:
        aggregate = merge.build_merge_group(
            repo, primary, [member["head"] for member in members]
        )
    except merge.MergeConflictError as exc:
        from reckon.crew.pending_landing import save_group
        from reckon.crew.recovery_repair_dispatch import dispatch_merge_repair

        member = next(member for member in members if member["head"] == exc.head)
        run_id = str(member["pointer"]["run_id"])
        # The intermediate candidate may include earlier members. Repair advice
        # must name the published primary, which the worker can actually merge.
        repair = {"head": exc.head, "main_revision": primary, "paths": exc.paths}
        group.setdefault("merge_repairs", {})[run_id] = repair
        save_group(group)
        dispatch_merge_repair(
            member["pointer"],
            head=exc.head,
            primary=primary,
            paths=exc.paths,
            promoted=bool(member.get("promotion")),
        )
        raise CrewError(
            f"merge-conflict: group member {run_id}: {', '.join(exc.paths)}"
        ) from exc
    scope = sorted(
        {
            path
            for member in members
            for path in (member["pointer"].get("node") or {}).get("write_paths", ())
        }
    )
    synthetic = {
        **pointer,
        "base_sha": primary,
        "node": {**(pointer.get("node") or {}), "write_paths": scope},
    }
    records = []
    commands = list(
        dict.fromkeys(
            str(member["pointer"].get("suite_command") or "") for member in members
        )
    )
    for command in commands:
        directory = (
            runs.run_dir(str(group["run_id"]))
            / "landing-measure"
            / "groups"
            / uuid.uuid4().hex
            / hashlib.sha256(command.encode()).hexdigest()
        )
        measured = _measure_delivery(
            {**synthetic, "suite_command": command},
            str(group["run_id"]),
            aggregate,
            str(repo),
            promoted=True,
            request={
                "config": dict(_measure_config(synthetic)),
                "logs_dir": str(directory),
                "primary": primary,
            },
        )
        guard = _measure_guard(measured)
        if guard:
            from reckon.crew.pending_landing import save_group

            group["refusal"] = {"signature": signature, "guard": guard}
            save_group(group)
            raise CrewError(guard)
        records.append(measured.as_dict())
    # Completion's publication check reads the leader's command and candidate.
    # All other commands' receipts remain on the durable group itself.
    _record_suite_evidence(
        leader,
        landing_measure.Measurement.from_dict(records[0]),
        promoted=True,
    )
    group.update(head=aggregate, primary=primary, measurements=records)
    from reckon.crew.pending_landing import save_group

    save_group(group)
    return aggregate


def _land_deliveries(settled_landings: set[str] | None = None) -> dict[str, Any]:
    settled_landings = settled_landings or set()
    landed: list[str] = []
    requested: list[str] = []
    skipped: list[dict[str, str]] = []
    obligations: list[dict[str, str]] = []
    deferred: list[str] = []
    deferred_reasons: dict[str, str] = {}
    measured_this_pass = False
    eligible = []
    live = sorted(runs.list_live(), key=_delivery_order)
    from reckon.crew.lost_session_work import (
        sessions_with_open_decision,
        skip_lost_session_landings,
    )

    lost_session_decision = sessions_with_open_decision()
    active_measurements = landing_measure.active_measurement_jobs(live)
    # One history read per project for the whole pass, not one per run: the
    # run directory holds thousands of entries on shared storage, and the pass
    # exists to stay off that cost.
    history: dict[str, list[dict[str, Any]]] = {}
    for pointer in live:
        from reckon.crew.pending_landing import (
            POINTER_RETIRED,
            group_path,
            retire_promoted_pointer,
        )

        if retire_promoted_pointer(pointer) == POINTER_RETIRED:
            continue
        group_id = str(pointer.get("landing_group") or "")
        if group_id and group_path(group_id).exists():
            continue
        if pointer.get("promotion_status") in {
            "promotion-requested",
            "promotion-running",
        }:
            continue
        if pointer.get("pending_landing_repair"):
            continue
        skipped_measurement = _measurement_run_skip(pointer)
        if skipped_measurement:
            skipped.append(
                {
                    "run_id": str(pointer.get("run_id") or ""),
                    "status": "measurement-run",
                    "reason": skipped_measurement,
                }
            )
            continue
        # A landing group containing a lost session's member is skipped with one
        # reason, rather than refused on every pass: nothing lands under a
        # session nobody can answer for, and the decision already names the work.
        lost_reason = skip_lost_session_landings(
            pointer, sessions=lost_session_decision
        )
        if lost_reason:
            skipped.append(
                {
                    "run_id": str(pointer.get("run_id") or ""),
                    "status": "lost-session",
                    "reason": lost_reason,
                }
            )
            continue
        if (
            str(pointer.get("role") or (pointer.get("node") or {}).get("role") or "")
            != "implement"
        ):
            continue
        run_id = str(pointer.get("run_id") or "")
        project = str(pointer.get("project") or "")
        if not run_id or not project:
            continue
        classified = recovery.classify_pointer(pointer)
        if classified.get("manifest_status") != "complete":
            continue
        head, tree = recovery._review_head_and_tree(pointer)
        if not head:
            continue
        # This pass just finished this run's landing at the head that landing
        # cited, so nothing here lands it again. Reading this pointer's reviews
        # would hold the run awaiting-review at whatever head a resume moved it
        # to — a revision no review read, and an obligation no later pass can
        # answer, because the run is already promoted.
        if run_id in settled_landings and _promoted_row_head(pointer, run_id):
            skipped.append({"run_id": run_id, "status": "landed-elsewhere"})
            continue
        entries = classified.get("manifest_commits") or ()
        delivered = _delivered_revision(entries)
        code_stamp = _landing_code_stamp()
        if not delivered:
            guard = _unreadable_entry_guard(entries)
            if guard:
                previous = pointer.get("admission_landing")
                if not _unreadable_entry_holds(previous, head, guard, code_stamp):
                    _record_attempt(
                        run_id,
                        head=head,
                        guard=guard,
                        status="refused",
                        code_stamp=code_stamp,
                        previous=previous,
                    )
                    obligations.append(
                        {
                            "run_id": run_id,
                            "session": str(pointer.get("session") or ""),
                            "guard": guard,
                        }
                    )
            continue
        if not recovery.same_revision(head, delivered) and not (
            _head_stands_past_the_delivery(pointer, head, delivered)
        ):
            continue
        # A coordinator's hold defers this delivery however clean its evidence
        # reads. It is skipped rather than refused: a refusal is a judgement
        # the pass makes and can retract, while a hold is the coordinator's
        # decision and ends only when it is released or the run delivers a new
        # head, which a hold a resume took stops covering.
        # The revision handed over is the head the pass resolved, not the
        # manifest's own spelling of it: a manifest may name its commit
        # abbreviated, and a hold taken against the full head must cover that
        # delivery rather than be read as naming a different one.
        hold_reason = delivery_hold_reason(pointer, head)
        if hold_reason:
            skipped.append({"run_id": run_id, "status": "held", "reason": hold_reason})
            continue
        # An acknowledged landing is deferred exactly as a hold defers it: the
        # coordinator recorded the deferral with ``crew ack``, and the pass may
        # not retract a decision it did not make. The acknowledgement is read
        # against its own ``until`` instant and named condition, so it stops
        # covering the run once it expires and the next pass lands it.
        acknowledged = runs.landing_acknowledgement(run_id, pointer)
        if acknowledged:
            skipped.append(
                {
                    "run_id": run_id,
                    "status": "acknowledged",
                    "reason": runs.acknowledgement_reason(acknowledged),
                }
            )
            continue
        from reckon.crew.review_landing import manual_landing_reason

        manual_reason = manual_landing_reason(pointer)
        if manual_reason:
            from reckon.crew.recovery_classification import _promotion_command

            remedy = _promotion_command(run_id, pointer, entries)
            if "crew complete" in remedy:
                remedy += " --land"
            previous = pointer.get("admission_landing") or {}
            if previous.get("guard") != manual_reason or previous.get("head") != head:
                _record_attempt(
                    run_id,
                    head=head,
                    guard=manual_reason,
                    status="refused",
                    code_stamp=_landing_code_stamp(),
                    review_stamp=manual_reason,
                    previous=previous,
                    remedy=remedy,
                )
                obligations.append(
                    {
                        "run_id": run_id,
                        "session": str(pointer.get("session") or ""),
                        "guard": manual_reason,
                    }
                )
            continue
        owed = _owed_review_tiers(pointer)
        reviews: dict[str, dict[str, Any] | None] = {}
        stale, stale_tier = "", ""
        read_errors: dict[str, str] = {}
        unreadable: dict[str, list[dict[str, str]]] = {}
        for tier in owed:
            try:
                record, described = _review_for_tier(project, run_id, head, tree, tier)
            except _UnreadableFigureReviewError as broken:
                record, described = None, ""
                unreadable[tier] = broken.records
            except (OSError, ValueError) as exc:
                record, described = None, ""
                read_errors[tier] = f"{type(exc).__name__}: {exc}"
            reviews[tier] = record
            if described and not stale:
                stale, stale_tier = described, tier
        command = _landing_command(pointer)
        primary = _primary_revision(pointer) if command else ""
        review_stamp = _owed_review_stamp(reviews)
        if primary and primary != head:
            review_stamp += ":" + primary
        suite_arms = _suite_arms(pointer)
        review_stamp = _suite_evidence_stamp(review_stamp, suite_arms)
        awaiting_tier = next(
            (
                tier
                for tier in owed
                if reviews.get(tier) is None and tier not in unreadable
            ),
            "",
        )
        stale_tier = stale_tier or awaiting_tier
        review = reviews.get(CODE_REVIEW_TIER)
        previous = pointer.get("admission_landing")
        if isinstance(previous, Mapping) and recovery.same_revision(
            str(previous.get("head") or ""), head
        ):
            if previous.get("status") == "attempting":
                guard = "automatic landing interrupted before a receipt"
                _record_attempt(
                    run_id,
                    head=head,
                    guard=guard,
                    status="refused",
                    code_stamp=code_stamp,
                    review_stamp=review_stamp,
                    previous=previous,
                )
                obligations.append(
                    {
                        "run_id": run_id,
                        "session": str(pointer.get("session") or ""),
                        "guard": guard,
                    }
                )
                continue
            if (
                previous.get("status") == "refused"
                and not pointer.get("merge_conflict")
                and _refusal_holds(previous, code_stamp, review_stamp)
            ):
                continue
        if stale or awaiting_tier or unreadable or read_errors:
            held_tier = stale_tier or awaiting_tier or next(iter(unreadable), "")
            held_tier = held_tier or next(iter(read_errors), "")
            _record_awaiting_review(
                run_id,
                pointer,
                head=head,
                code_stamp=code_stamp,
                review_stamp=review_stamp,
                tier=held_tier or CODE_REVIEW_TIER,
                stale_head=stale,
                read_error=read_errors.get(held_tier, ""),
                unreadable=unreadable.get(held_tier, ()),
            )
            continue
        incomplete = next(
            (
                tier
                for tier in owed
                if not _review_tier_is_complete(tier, reviews.get(tier))
            ),
            "",
        )
        if incomplete == FIGURE_REVIEW_TIER:
            findings = _undisposed_figure_findings(reviews.get(incomplete))
            if findings:
                _record_awaiting_review(
                    run_id,
                    pointer,
                    head=head,
                    code_stamp=code_stamp,
                    review_stamp=review_stamp,
                    tier=incomplete,
                    findings=findings,
                )
                continue
        if incomplete:
            guard = (
                "review acceptance: a blocking finding or an incomplete record"
                if incomplete == CODE_REVIEW_TIER
                else "review acceptance: "
                + figure_review_refusal(project, run_id, head, tree=tree)
            )
            _record_attempt(
                run_id,
                head=head,
                guard=guard,
                status="refused",
                code_stamp=code_stamp,
                review_stamp=review_stamp,
                previous=previous,
            )
            obligations.append(
                {
                    "run_id": run_id,
                    "session": str(pointer.get("session") or ""),
                    "guard": guard,
                }
            )
            continue
        # A run whose own evidence states a red or unreadable suite is left to
        # its coordinator: the landing measures a pair of its own, but a gate the
        # run itself did not come back clean on is a coordinator's decision, not
        # the admission service's. Refusing here also keeps the expensive
        # measurement off a run that cannot be promoted.
        # A reviewed head the primary branch already carries needs no landing:
        # settling it here is finished by the same release path a promoted run
        # whose merge completed goes through, and it costs no promotion request
        # and no gate replay. A head the branch carries while one of its changed
        # paths is gone is a different fact — a delivery the primary no longer
        # holds — and is reported rather than settled or promoted.
        carried, carried_detail = _primary_carries_the_delivery(
            pointer, head, _primary_revision(pointer)
        )
        if carried == "carried":
            try:
                row = _ledger_row(pointer, run_id)
            except CrewError:
                row = None
            status, release_refusal = settle_a_carried_delivery(pointer, row)
            if status == CARRIED_SETTLED:
                skipped.append({"run_id": run_id, "status": "landed-elsewhere"})
            else:
                skipped.append(
                    {
                        "run_id": run_id,
                        "status": "landed-elsewhere-held",
                        "reason": release_refusal,
                    }
                )
            continue
        if carried == "removed":
            guard = (
                "the primary branch carries this run's head but not its change: "
                + carried_detail
            )
            previous = pointer.get("admission_landing")
            holds = (
                isinstance(previous, Mapping)
                and previous.get("status") == "refused"
                and previous.get("guard") == guard
                and recovery.same_revision(str(previous.get("head") or ""), head)
            )
            if not holds:
                _record_attempt(
                    run_id,
                    head=head,
                    guard=guard,
                    status="refused",
                    code_stamp=_landing_code_stamp(),
                    previous=previous,
                    remedy=(
                        "the delivered change is no longer on the primary branch; "
                        "dispatch a fresh node for it"
                    ),
                )
                obligations.append(
                    {
                        "run_id": run_id,
                        "session": str(pointer.get("session") or ""),
                        "guard": guard,
                    }
                )
            continue
        # Only a run whose manifest carries arms has anything for the guard to
        # read, so the documentation classification (a git diff) is taken only
        # where it can change the verdict. The classifier is the measurement's
        # own, read with the same primary revision, so the guard and promotion
        # cannot disagree about which deliveries are documentation.
        from reckon.crew import promotion_records

        documentation_only = bool(
            suite_arms
        ) and promotion_records._delivery_changes_no_measured_input(
            pointer, head, primary
        )
        red_suite = _red_suite_guard(suite_arms, review, documentation_only)
        if red_suite:
            _record_attempt(
                run_id,
                head=head,
                guard=red_suite,
                status="refused",
                code_stamp=code_stamp,
                review_stamp=review_stamp,
                previous=previous,
            )
            obligations.append(
                {
                    "run_id": run_id,
                    "session": str(pointer.get("session") or ""),
                    "guard": red_suite,
                }
            )
            continue
        # A head that conflicts with the primary branch cannot be landed at all,
        # so it is refused before the expensive measurement rather than after
        # it, and the refusal names the paths the next writer must resolve.
        conflict_primary = _primary_revision(pointer)
        conflicting = _merge_conflicts(
            {**pointer, "merge_primary_revision": conflict_primary}, head
        )
        if conflicting:
            from reckon.crew.recovery_repair_dispatch import dispatch_merge_repair

            primary = conflict_primary
            repair = dispatch_merge_repair(
                pointer, head=head, primary=primary, paths=conflicting
            )
            guard = (
                f"merge-conflict: the head conflicts with the primary branch at {primary}: "
                + ", ".join(conflicting)
            )
            _record_attempt(
                run_id,
                head=head,
                guard=guard,
                status="refused",
                code_stamp=code_stamp,
                review_stamp=review_stamp,
                previous=previous,
                remedy=str(repair["advice"]),
            )
            obligations.append(
                {
                    "run_id": run_id,
                    "session": str(pointer.get("session") or ""),
                    "guard": guard,
                }
            )
            continue
        if _landed_elsewhere(pointer, run_id):
            skipped.append({"run_id": run_id, "status": "landed-elsewhere"})
            continue
        # A refusal the same head, armed command and primary reproduces is not
        # measured again: the suite run would spend itself and refuse the same
        # way. The hold is applied here, before grouping, so a held run that a
        # sibling's delivery would make group-compatible is not measured on the
        # grouped path either. The obligation was raised when it was first
        # refused, so nothing is reported here.
        if _reproducible_refusal_holds(
            previous,
            head=head,
            command=_landing_command(pointer),
            primary=conflict_primary,
            base=str(pointer.get("base_sha") or "").strip(),
        ):
            continue
        eligible.append(
            (
                pointer,
                run_id,
                project,
                head,
                tree,
                code_stamp,
                review_stamp,
                previous,
                conflict_primary,
            )
        )
    grouped = _queue_landing_groups(eligible)
    requested.extend(grouped)
    for (
        pointer,
        run_id,
        project,
        head,
        tree,
        code_stamp,
        review_stamp,
        previous,
        primary,
    ) in eligible:
        if run_id in grouped:
            continue
        command = _landing_command(pointer)
        measured = (
            _stored_measurement(run_id, head, command, primary, pointer)
            if primary
            else None
        )
        if measured is not None:
            # The stored head is this head: reuse it, and re-apply it to the
            # pointer so a promoted pass still records what it measured on.
            _record_suite_evidence(run_id, measured)
        elif (_measure_config(pointer).get("landing") or {}).get(
            "measure_partition"
        ) or pointer.get("landing_measurement_job"):
            if project not in history:
                history[project] = _pass_history(live, project)
            try:
                measured = _scheduled_measurement(
                    pointer,
                    run_id,
                    head,
                    primary,
                    history[project],
                    active_measurements,
                )
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                job = pointer.get("landing_measurement_job")
                if isinstance(job, Mapping):
                    # A job the scheduler ended took its result with it, but not
                    # the note its arm left: record what the attempt read so the
                    # retry is sized from it rather than from the floor it died
                    # under.
                    _record_timed_out_attempt(run_id, job, str(exc), project)
                    active_measurements.discard(run_id)
                    runs._mutate_pointer(
                        run_id,
                        lambda record, job=job: {
                            **record,
                            "landing_measurement_job": {**job, "status": "failed"},
                        },
                    )
                measured = landing_measure.Measurement(
                    command=command,
                    suite={},
                    population={},
                    head=head,
                    unreadable=str(exc),
                )
            if measured is None:
                deferred.append(run_id)
                deferred_reasons[run_id] = (
                    "the measurement job is pending or its in-flight width is full"
                )
                continue
        elif command and measured_this_pass:
            deferred.append(run_id)
            deferred_reasons[run_id] = (
                "another delivery was already measured in this pass, so its "
                "suite pair was not run a second time"
            )
            continue
        else:
            if project not in history:
                history[project] = _pass_history(live, project)
            stored = history[project]
            try:
                measured = _measure_delivery(pointer, run_id, head, tree, stored)
            except _LandedElsewhereError:
                skipped.append({"run_id": run_id, "status": "landed-elsewhere"})
                continue
            measured_this_pass = measured_this_pass or measured is not None
            if measured is not None:
                # A run measured in this pass is part of its project's history
                # for the runs judged after it.
                stored.append(measured.as_dict())
        measure_guard = _measure_guard(measured)
        remedy = ""
        if (
            measure_guard
            and not command
            and measured is not None
            and str(measured.unreadable).startswith(
                landing_measure.REASON_ARMED_NO_SUITE_COMMAND
            )
        ):
            measure_guard, remedy = _unarmed_landing_refusal(run_id, head)
        if measure_guard:
            _record_attempt(
                run_id,
                head=head,
                guard=measure_guard,
                status="refused",
                code_stamp=code_stamp,
                review_stamp=review_stamp,
                previous=previous,
                command=command,
                primary=primary,
                base=str(pointer.get("base_sha") or "").strip(),
                remedy=remedy,
            )
            obligations.append(
                {
                    "run_id": run_id,
                    "session": str(pointer.get("session") or ""),
                    "guard": measure_guard,
                }
            )
            continue
        if (
            measured is not None
            and primary
            and _primary_revision(pointer) != primary
            and not _moved_primary_keeps_the_measurement(
                pointer, primary, _primary_revision(pointer)
            )
        ):
            deferred.append(run_id)
            deferred_reasons[run_id] = (
                "the primary moved during the measurement by a commit that "
                "changes the measured inputs, so the pair was taken against a "
                "product the landing will no longer produce"
            )
            continue
        if _landed_elsewhere(pointer, run_id):
            skipped.append({"run_id": run_id, "status": "landed-elsewhere"})
            continue
        # The review's non-blocking findings do not hold the landing, and the
        # finding a reviewer raised must not vanish with the pointer that
        # carried it. Each one is deferred only once the landing has succeeded:
        # a refusal here leaves the run unlanded, and recording a deferral would
        # say a landing happened that did not.
        try:
            _record_attempt(
                run_id,
                head=head,
                guard="crew land",
                status="attempting",
                code_stamp=code_stamp,
                review_stamp=review_stamp,
                previous=previous,
            )
        except CrewError:
            if _landed_elsewhere(pointer, run_id):
                skipped.append({"run_id": run_id, "status": "landed-elsewhere"})
                continue
            raise
        try:
            accepted, guard = _land(run_id)
        except CrewError:
            if _landed_elsewhere(pointer, run_id):
                skipped.append({"run_id": run_id, "status": "landed-elsewhere"})
                continue
            raise
        except (OSError, ValueError) as exc:
            accepted, guard = False, f"{type(exc).__name__}: {exc}"
        if (
            not accepted
            and "no live run" in guard
            and _landed_elsewhere(pointer, run_id)
        ):
            skipped.append({"run_id": run_id, "status": "landed-elsewhere"})
            continue
        if accepted and guard == "promotion-requested":
            requested.append(run_id)
            continue
        if accepted:
            from reckon.crew.stage_receipts import record_stage

            record_stage(run_id, "landing")
            landed.append(run_id)
            try:
                from reckon.crew import review_dispositions as dispositions_module

                dispositions_module.record_landed_deferrals(
                    project, run_id, reviewed_head_sha=head
                )
            except (OSError, ValueError) as exc:
                # The landing stands; only the record of what the reviewer
                # raised is missing, so the run is reported and not unlanded.
                obligations.append(
                    {
                        "run_id": run_id,
                        "session": str(pointer.get("session") or ""),
                        "guard": (
                            "the run landed but its review's non-blocking "
                            "findings could not be recorded as deferred: "
                            f"{type(exc).__name__}: {exc}"
                        ),
                    }
                )
            beat_refusal = _landing_beat(pointer, run_id)
            if beat_refusal:
                obligations.append(
                    {
                        "run_id": run_id,
                        "session": str(pointer.get("session") or ""),
                        "guard": beat_refusal,
                    }
                )
        else:
            guard = guard or "crew land refused without a guard"
            remedy = _landing_remedy(pointer, guard)
            _record_attempt(
                run_id,
                head=head,
                guard=guard,
                status="refused",
                code_stamp=code_stamp,
                review_stamp=review_stamp,
                previous=previous,
                remedy=remedy,
            )
            refused = {
                "run_id": run_id,
                "session": str(pointer.get("session") or ""),
                "guard": guard,
            }
            if remedy:
                refused["remedy"] = remedy
            obligations.append(refused)
    result = {
        "landed": landed,
        "obligations": obligations,
        "deferred": deferred,
        # A pass row reports how much of the measurement width this pass is
        # using, so a fleet landing two an hour while sixteen are ready is read
        # from its own record rather than inferred from timestamps.
        "measurements_in_flight": len(active_measurements),
    }
    if requested:
        result["promotion_requested"] = requested
    if deferred_reasons:
        result["deferred_reasons"] = deferred_reasons
    if skipped:
        result["skipped"] = skipped
    return result
