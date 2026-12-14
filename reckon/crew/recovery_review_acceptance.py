# ruff: noqa: I001, UP035
from __future__ import annotations

import hashlib
import json
import subprocess
import threading
from collections import OrderedDict
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from reckon import review_tiers
from reckon.crew import runs
from reckon.crew import review as review_module
from reckon.crew.resume import hold_reason as delivery_hold_reason
from reckon.crew.node import (
    CrewError,
)
from reckon.crew.runs import (
    list_live,
    record_process_alive,
)


#: The reason a non-blocking finding is recorded under when the landing pass
#: lands the run it was raised against. The emissary is the landing pass itself,
#: so the reason names where the judgement was made rather than what the
#: reviewer thought.
LANDED_NON_BLOCKING_REASON = "non-blocking, noted at landing"


def _stored_findings(review: Mapping[str, Any]) -> list[dict[str, Any]]:
    """A stored review's findings, enumerated as every other reader enumerates them.

    The repair reflex, the findings surface and the disposition writer all read
    a record through :func:`reckon.crew.repair.review_findings`, which skips an
    entry that states no claim because no reader can answer it back. This gate
    and the exemption writer beside it use that same enumeration, so an index
    the landing pass exempts is the index the writer keys the disposition
    against rather than one counted over entries the readers drop.
    """
    from reckon.crew import repair as repair_module

    return repair_module.review_findings(review)


def _finding_blocks(finding: Mapping[str, Any]) -> bool:
    """Whether one stored finding withholds the run's landing.

    Only a declared non-blocking severity is excused. A finding that declares
    nothing — no key, an empty value, a word outside the vocabulary — is a
    judgement the reviewer left unstated, and the repair reflex treats that as
    blocking; a gate that read it as non-blocking would let an unreadable
    severity slip a reviewer's finding past the landing.
    """
    severity = review_module.declared_severity(finding)
    return severity is None or severity == review_module.BLOCKING_FINDING_SEVERITY


def _blocking_finding_indexes(review: Mapping[str, Any] | None) -> tuple[int, ...]:
    """The indexes of the findings that withhold the run's landing."""
    if not isinstance(review, Mapping):
        return ()
    return tuple(
        index
        for index, finding in enumerate(_stored_findings(review))
        if _finding_blocks(finding)
    )


def _excusable_finding_indexes(review: Mapping[str, Any] | None) -> tuple[int, ...]:
    """The indexes of the findings nobody has answered and landing may excuse.

    A finding that already carries a disposition is its author's answer, written
    before the run reached here: a coordinator folds it into a follow-up node
    and names that node, or exempts it with a reason of their own. Recording an
    exemption over such an entry replaces the answer with this module's own and
    loses the node a fold names, so an answered finding is not excused again.
    """
    from reckon.crew import findings as findings_module

    if not isinstance(review, Mapping):
        return ()
    return tuple(
        index
        for index, finding in enumerate(_stored_findings(review))
        if not _finding_blocks(finding)
        and findings_module.finding_disposition(review, index) == "open"
    )


def _scores_are_in_range(review: Mapping[str, Any]) -> bool:
    """Whether every stored dimension score is a whole number the rubric allows.

    The parser refuses to write a score outside ``0..REVIEW_MAX_SCORE``, so a
    record carrying one was written by something other than the parser — an
    older writer, a hand edit, a repair that rewrote the file. The scores are
    what every later reader compares against, and a figure outside the schema
    would make those comparisons meaningless, so the landing rule treats such a
    record as unread rather than landing on it.
    """
    scores = review.get("scores")
    if not isinstance(scores, Mapping):
        return False
    for value in scores.values():
        if isinstance(value, bool) or not isinstance(value, int):
            return False
        if not 0 <= value <= review_module.REVIEW_MAX_SCORE:
            return False
    return True


def _record_is_complete(review: Mapping[str, Any] | None) -> bool:
    """Whether a stored review carries every measure the landing rule reads.

    Two questions, one answer: the record holds the measures the rubric asks
    for, and every score it holds is one the schema allows. Both are schema
    checks on the same record, so a reader asking whether a review may land asks
    them together — a record that fails either is one this rule cannot read.
    """
    return _review_is_complete(review) and _scores_are_in_range(review or {})


def _review_accepts_promotion(review: Mapping[str, Any] | None) -> bool:
    """Whether a stored review is clean enough to promote the run it read.

    Clean means complete — every dimension scored, every score inside the
    schema, and a total parsed — with no finding that withholds the landing. The
    score sets no bar: a reviewer who scored the work low has said so in the
    scores, and a run whose review raised nothing blocking is landed on that
    judgement rather than held from a coordinator who would read the same
    record. A review that states a non-blocking finding still accepts: the
    reviewer judged it not to hold the node, so it is recorded against the run
    as exempted at landing.
    """
    if not _record_is_complete(review):
        return False
    return not _blocking_finding_indexes(review)


def record_landed_exemptions(
    project: str,
    reviewed_run_id: str,
    review: Mapping[str, Any],
    *,
    reviewed_head_sha: str | None = None,
    base_dir: str | Path | None = None,
) -> list[int]:
    """Record the review's unanswered non-blocking findings as exempted.

    A run lands because its review raised nothing blocking, so a finding nobody
    answered must not vanish with the pointer that carried it: it is written
    into the stored record's own dispositions, naming the landing pass and the
    reason, and returned. A finding that already carries a disposition is
    skipped — it is the answer its author gave, and this writer would replace a
    fold's node with a reason of its own. The record rewritten is the one for
    the head this review read, so an exemption recorded against one revision
    never speaks for another.
    """
    from reckon.crew import review_dispositions

    # The dispositions are read from the record this writer rewrites, not from
    # the mapping the caller holds: a caller that parsed a review in memory
    # carries no dispositions, and reading them there would report every
    # finding unanswered and overwrite the answers the store already holds.
    stored = review_dispositions.stored_record_for_disposition(
        project,
        reviewed_run_id,
        base_dir=base_dir,
        reviewed_head_sha=reviewed_head_sha,
    )
    answered = stored if isinstance(stored, Mapping) else review
    recorded: list[int] = []
    for index in _excusable_finding_indexes(answered):
        review_dispositions.record_finding_disposition(
            project,
            reviewed_run_id,
            index,
            kind="exempted",
            reason=LANDED_NON_BLOCKING_REASON,
            reviewed_head_sha=reviewed_head_sha,
            base_dir=base_dir,
        )
        recorded.append(index)
    return recorded


def _recorded_gate_passed(
    record: Mapping[str, Any],
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """The run's recorded gate check when it passed and its named commits.

    The gate a run records is its own manifest's evidence — the command under
    ``tests``, the log under ``test_logs`` and the ``EXIT=`` line the log
    carries — read through the same resolver a promotion fills its evidence
    from. A command with no exit status of zero, or no command at all, is not a
    passing gate and acceptance stands down for it, unless the head arm adds no
    failure to its base arm and the manifest lists the run's own passing gate
    log beside those arms. The resolved check and the commits the manifest names
    are returned together, so the caller can both
    re-run the same command at the merged head and require those commits to be
    on the branch that head names.
    """
    from reckon.crew import promotion as promotion_module

    gate_check, commits = promotion_module._default_gate_evidence_from_manifest(
        record, verdict="passed", gate_check=None, commits=()
    )
    if not str(gate_check.get("command") or "").strip():
        return None, ()
    if gate_check.get("exit_status") != 0:
        gate_check = _gate_beside_red_suite_arms(record, gate_check)
        if gate_check is None:
            return None, ()
    return gate_check, tuple(commits)


def _landed_while_attempting(
    project: str, run_id: str, checkout: Path | None
) -> dict[str, Any] | None:
    """The landing a delivery received while its acceptance attempt ran.

    A sweep measures the gate against the merged head and only then reaches the
    run's record. A landing that promotes and merges the same run inside that
    window retires the pointer the attempt is about to read, so the read fails
    on a missing file for a run that has arrived.

    The promotion the store holds is the landing's own record, and the branch
    is asked whether it carries the promoted head. No recorded promotion, a
    rejected gate, or a head no branch carries answers ``None`` so the missing
    record is refused in the caller's own words.
    """
    from reckon.crew import merge, pending_landing, promotion_requests, review_landing

    try:
        recorded = promotion_requests._recorded_promotion(
            {"run_id": run_id, "project": project}
        )
    except (CrewError, OSError, ValueError):
        return None
    if recorded is None:
        return None
    row = recorded.get("record")
    row = row if isinstance(row, Mapping) else {}
    # A promotion that recorded a gate other than an accepted one rejected the
    # delivery; the run's head being on the branch does not make it landed.
    if str(row.get("gate") or "").strip().lower() not in (
        review_landing.ACCEPTED_GATE_VERDICTS
    ):
        return None
    head = str(
        recorded.get("promoted_revision") or row.get("promoted_revision") or ""
    ).strip()
    repository = checkout
    if repository is None:
        named = str(row.get("repo") or "").strip()
        repository = Path(named).expanduser() if named else None
    if not head or repository is None or not repository.is_dir():
        return None
    try:
        primary = merge._rev_parse(repository, "HEAD")
    except (OSError, merge.MergeError):
        return None
    try:
        if not primary or not merge._is_ancestor(repository, head, primary):
            return None
        land_commit = pending_landing._carrying_commit(repository, head, primary)
    except (OSError, ValueError):
        return None
    return {
        "run_id": run_id,
        "accepted": True,
        "promoted": True,
        "landed": True,
        "land_commit": land_commit,
        "commits": [head],
        "promoted_revision": head,
        "record": dict(row),
        "ledger": {
            "path": str((recorded.get("ledger") or {}).get("path") or ""),
            "promoted_by": str(row.get("promoted_by") or ""),
        },
    }


def _gate_beside_red_suite_arms(
    record: Mapping[str, Any], gate_check: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The run's own passing gate log when its suite arms carry inherited failures.

    The gate a run records is read from its ``after_suite`` arm first, because
    that arm is the run's statement of what it measured at its head. On a
    primary branch that carries failures, every head arm exits non-zero on
    failures the base arm already carries, so that log is never the passing
    gate and acceptance stands down on a run that added nothing.

    The pass is still in the manifest: the log the run's own gate command wrote,
    listed under ``test_logs``. When the head arm adds no failure to its base
    arm, that log is the gate acceptance re-runs, whatever the suite arms'
    statuses. A head arm that adds a failure, an arm that never reached a count,
    or a run with no passing log beside its arms is left to the ordinary
    refusal.
    """
    from reckon.crew.promotion_checks import _fresh_manifest
    from reckon.crew.promotion_records import _gate_log_beside_red_suite_arms

    command = str(gate_check.get("command") or "").strip()
    if not command:
        return None
    manifest = _fresh_manifest(record)
    if manifest is None:
        return None
    passing = _gate_log_beside_red_suite_arms(record, manifest)
    if not passing:
        return None
    return {"command": command, "log_path": passing, "exit_status": 0}


#: The checkout has no branch checked out, so the branch a remote comparison
#: would be made against is unknown. It is not an unreachable remote: the
#: repair is to check the primary branch out, and retrying changes nothing.
DETACHED_HEAD = "detached-head"

#: The run names a commit this checkout cannot resolve, so its ancestry cannot
#: be asked at all. Not an unreachable remote either: the repair is to fetch the
#: commit or correct the citation, not to retry the network.
UNRESOLVABLE_COMMIT = "unresolvable-commit"


def _checked_out_branch(repository: Path) -> tuple[str, str]:
    """The branch the checkout carries, or an empty name and the reason it has none."""
    probe = subprocess.run(
        ["git", "-C", str(repository), "symbolic-ref", "--quiet", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.stdout.strip(), (probe.stderr or probe.stdout).strip()


def _names_a_commit(repository: Path, revision: str) -> bool:
    """Whether ``revision`` resolves to a commit in the checkout's object store."""
    from reckon.crew.recovery import _resolve_commit

    return bool(_resolve_commit(repository, revision))


def _commits_missing_from(
    repository: Path, commits: Sequence[str]
) -> tuple[list[str], dict[str, Any] | None]:
    """The named commits the remote primary branch does not carry, and any refusal.

    A run's work is only landable once a coordinator has merged it onto the
    branch the remote carries. A checkout whose ``main`` was fast-forwarded and
    whose push then failed carries the run's commits locally while the remote
    has never seen them, so reading the checkout's own HEAD would promote work
    no other reader can find. The answer therefore comes from the module that
    lands work, :func:`reckon.crew.merge.head_on_remote_branch`, and is the
    same ancestry the merge lands by rather than a second convention.

    The remote is the authority, so an answer that is not "on the branch" is
    never read as "not missing". A remote that cannot be read, one carrying no
    primary ref, and a checkout configuring no remote at all each return a
    refusal naming the cause the coordinator must repair, because each would
    otherwise promote work no other reader can find. A detached HEAD and a
    commit this checkout cannot resolve are told apart from the remote causes
    for the same reason: they have different repairs, and reporting either as
    an unreachable remote sends the coordinator to the network for a checkout
    that needs a branch or a fetch.
    """
    from reckon.crew import merge as merge_module

    shas = [str(commit).strip() for commit in commits if str(commit).strip()]
    if not shas:
        return [], None
    branch, branch_detail = _checked_out_branch(repository)
    if not branch:
        return [], {"cause": DETACHED_HEAD, "detail": branch_detail}
    missing: list[str] = []
    for sha in shas:
        if not _names_a_commit(repository, sha):
            return [], {"cause": UNRESOLVABLE_COMMIT, "head": sha}
        try:
            answer = merge_module.head_on_remote_branch(repository, sha, branch=branch)
        except merge_module.MergeError as fault:
            return [], {
                "cause": merge_module.REMOTE_UNREACHABLE,
                "head": sha,
                "remote": "origin",
                "branch": branch,
                "detail": str(fault),
            }
        cause = answer.get("cause")
        if cause is not None:
            return [], {
                "cause": cause,
                "head": sha,
                "remote": answer.get("remote"),
                "branch": answer.get("branch") or branch,
                "detail": answer.get("detail"),
            }
        if not answer.get("on_branch"):
            missing.append(sha)
    return missing, None


def _remote_unreadable_reason(
    refusal: Mapping[str, Any], commits: Sequence[str]
) -> str:
    """Why acceptance could not ask the remote, in the words a coordinator reads.

    Each cause names the repair it needs rather than one blanket "could not
    read the remote": a detached checkout is fixed by checking out the primary
    branch, an unresolvable commit by fetching it or correcting the citation,
    an absent remote by configuring one, and only an unreachable remote is a
    network problem.
    """
    from reckon.crew import merge as merge_module

    names = ", ".join(
        str(commit).strip()[:12] for commit in commits if str(commit).strip()
    )
    cause = refusal.get("cause")
    remote = str(refusal.get("remote") or "origin")
    branch = str(refusal.get("branch") or "the primary branch")
    if cause == DETACHED_HEAD:
        return (
            "the checkout's HEAD is detached, so there is no primary branch to "
            f"compare the run's commits ({names}) against; check the primary "
            "branch out"
        )
    if cause == UNRESOLVABLE_COMMIT:
        return (
            f"the checkout cannot resolve commit {refusal.get('head')}, so the "
            f"run's commits ({names}) cannot be shown to be on {branch}; fetch "
            "the commit or correct the citation"
        )
    if cause == merge_module.REMOTE_UNCONFIGURED:
        return (
            f"the checkout configures no {remote} remote, so there is no "
            f"remote {branch} to show the run's commits ({names}) on; add the "
            "remote, or merge and push the run"
        )
    if cause == merge_module.REMOTE_UNREACHABLE:
        return (
            f"{remote} could not be read, so it is unknown whether the run's "
            f"commits ({names}) are on {branch}: "
            f"{str(refusal.get('detail') or '').strip()}"
        )
    return (
        f"{remote} carries no {branch}, so the run's commits ({names}) are not "
        "on the primary branch"
    )


def _acceptance_input_view(
    pointer: Mapping[str, Any],
    head: str,
    tree: Path | None,
    review: Mapping[str, Any] | None,
    gate: Mapping[str, Any] | None,
    commits: Sequence[str],
) -> dict[str, Any]:
    """The run, review and gate judged, without observing the remote.

    The mapping is kept rather than only its digest because a judgement that
    finds the inputs moved has to name which of them moved: a reader told a run
    keeps moving needs to know what to hold still, and two digests differing
    says nothing about that.
    """
    from .recovery_memo import (
        _file_identity,
        _gate_log_verdict_identity,
        _worktree_head_identity,
    )

    fields = (
        "run_id",
        "project",
        "repo",
        "worktree",
        "base_sha",
        "node",
        "attempt",
        "attempt_kind",
        "phase",
        "pid",
        "pid_start_time",
        "session_id",
        "backend",
        "agent",
        "log_path",
        "resume_launch_in_flight",
        "delivery_hold",
        "manifest_path",
    )
    checkout = str(pointer.get("repo") or "")
    manifest = str(pointer.get("manifest_path") or "")
    gate_log = str((gate or {}).get("log_path") or "")
    return {
        "pointer": {field: pointer.get(field) for field in fields},
        "head": head,
        "tree_head": _worktree_head_identity(tree),
        "checkout_head": _worktree_head_identity(Path(checkout)) if checkout else "",
        "checkout_exists": _checkout_is_a_directory(checkout) if checkout else False,
        "review": review,
        "gate": gate,
        "commits": list(commits),
        "manifest": _file_identity(manifest) if manifest else "",
        "gate_log": (
            _gate_log_verdict_identity(
                gate_log, run_id=str(pointer.get("run_id") or "")
            )
            if gate_log
            else ""
        ),
    }


def _checkout_is_a_directory(checkout: str) -> bool:
    """Whether the run's checkout is on disk, asked defensively.

    A path a reader cannot stat is not a checkout this judgement can read a
    merged gate against, so it answers False rather than raising out of the
    identity a refusal is compared under.
    """
    try:
        return Path(checkout).is_dir()
    except OSError:
        return False


#: How many judgements one run may spend finding its inputs moved under it.
#: Three is the count the plan states: a run whose pointer, review or gate moves
#: once settles on the next sweep, while a run that keeps moving is not judged
#: forever — it is reported with what moved and left to its coordinator.
INPUTS_MOVED_ATTEMPTS = 3

#: The words a refusal uses when the judgement, not the run, is what failed: the
#: inputs moved between the read and the write, so the verdict describes a state
#: that no longer exists. The sweep reads this sentence to judge the run again
#: rather than leave it refused, so it states the fact and stands as the refusal
#: for every attempt inside the budget.
INPUTS_MOVED_REASON = "the run or its acceptance inputs changed while it was judged"


def _moved_inputs(
    before: Mapping[str, Any], after: Mapping[str, Any], *, limit: int = 6
) -> list[str]:
    """Which judged inputs differ between two readings, named for a reader.

    A mapping compared as a whole says only that it moved; a coordinator told a
    run keeps changing needs the field. The pointer is compared field by field
    so a run that moved its attempt says so, and everything else is compared as
    one value because it is a revision, a store record or a file identity.
    """
    moves: list[str] = []

    def note(name: str, was: Any, now: Any) -> None:
        moves.append(f"{name} {_input_value(was)} -> {_input_value(now)}")

    for key in sorted(set(before) | set(after)):
        was, now = before.get(key), after.get(key)
        if isinstance(was, Mapping) and isinstance(now, Mapping):
            for field in sorted(set(was) | set(now)):
                if was.get(field) != now.get(field):
                    note(f"{key}.{field}", was.get(field), now.get(field))
        elif was != now:
            note(key, was, now)
    return moves[:limit]


def _input_value(value: Any) -> str:
    """One input's value, short enough to sit inside a refusal sentence."""
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, sort_keys=True, default=str)
    )
    text = " ".join(text.split())
    return text if len(text) <= 40 else text[:37] + "..."


def _inputs_moved_path(run_id: str) -> Path:
    return runs.run_dir(run_id) / "acceptance-inputs-moved.json"


def _record_inputs_moved(
    run_id: str, before: Mapping[str, Any], after: Mapping[str, Any]
) -> tuple[int, list[str]]:
    """Count this judgement against the run's attempt budget.

    An attempt is spent per judgement that found its own inputs move under it,
    which is what a run that keeps changing looks like from here: each sweep
    reads a state, the write lands on another, and the count is the only durable
    evidence that the run is not settling. The moves are kept beside it so the
    refusal that gives up names them without re-reading a state that has since
    moved again.
    """
    path = _inputs_moved_path(run_id)
    try:
        prior = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        prior = None
    attempts = int((prior or {}).get("attempts") or 0) + 1
    moved = _moved_inputs(before, after)
    with suppress(OSError):
        runs._write_json(
            path,
            {"attempts": attempts, "moved": moved, "at": _utc_now()},
        )
    return attempts, moved


def _reset_inputs_moved(run_id: str) -> None:
    """Clear the attempt budget once a judgement's inputs held still.

    The count measures how many judgements a run spends on a state it will not
    keep, so a judgement that got past the identity check settles the question;
    a later movement starts a fresh count rather than inheriting one.
    """
    with suppress(OSError):
        _inputs_moved_path(run_id).unlink(missing_ok=True)


def _utc_now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()


def _inputs_digest(view: Mapping[str, Any]) -> str:
    """The identity a judgement's inputs are compared under."""
    return hashlib.sha256(
        json.dumps(view, sort_keys=True, default=str).encode()
    ).hexdigest()


def _judge_again_on_moved_inputs(
    run_id: str, before: Mapping[str, Any], after: Mapping[str, Any]
) -> dict[str, Any]:
    """The outcome of a judgement whose inputs moved under it.

    The refusal is right for the moment it describes and wrong as the run's
    fate: the state it refused no longer exists, so the verdict has to be taken
    again against the inputs that replaced it. The run is told to be judged
    again on the next sweep while it has attempts left, and after
    :data:`INPUTS_MOVED_ATTEMPTS` of them it is refused for a run that will not
    hold still, naming what moved.
    """
    attempts, moved = _record_inputs_moved(run_id, before, after)
    if attempts < INPUTS_MOVED_ATTEMPTS:
        return {
            "run_id": run_id,
            "accepted": False,
            "reason": INPUTS_MOVED_REASON,
            "retry": True,
            "attempts": attempts,
            "attempt_limit": INPUTS_MOVED_ATTEMPTS,
            "moved": moved,
        }
    named = ", ".join(moved) if moved else "inputs this run does not record"
    return {
        "run_id": run_id,
        "accepted": False,
        "reason": (
            f"{INPUTS_MOVED_REASON} {attempts} times, so the run is not settling; "
            f"the last changes were: {named}"
        ),
        "attempts": attempts,
        "attempt_limit": INPUTS_MOVED_ATTEMPTS,
        "moved": moved,
    }


def _acceptance_remote_inputs(checkout: Path | None, commits: Sequence[str]) -> list:
    """The remote tip and commit availability that can release a refusal.

    Read the remote even when a refusal is cached: a push from another checkout
    moves no local ref, but makes an unmerged run eligible for acceptance.
    """
    from reckon.crew import merge

    if checkout is None or not checkout.is_dir() or not commits:
        return []
    branch, detail = _checked_out_branch(checkout)
    remote_head, _route, remote_detail = (
        merge._read_remote_head(checkout, "origin", branch)
        if branch
        else (None, None, "")
    )
    return [
        branch,
        detail,
        remote_head,
        remote_detail,
        [_names_a_commit(checkout, commit) for commit in commits],
    ]


def accept_clean_review(
    pointer: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Promote the reviewed run when its stored review is clean.

    When a review run completes with a stored record that is complete and
    carries no blocking finding, the reviewed run is promoted without a
    coordinator, whatever its scores: the non-blocking findings it
    does carry are recorded as deferred, by the writer the landing path uses, the
    commits its manifest names must already be ancestors of the repository's head,
    the run's own recorded gate
    must already have passed, the gate is re-run against the repository's
    current head with the run merged, and on all of those passing the run is
    promoted with ``promoted_by: review-acceptance`` on its ledger row.
    An implementation not yet on primary is measured at its merge candidate
    and landed through the same publication path a coordinator uses. Conflicts,
    a failed merged gate and a plan reserving manual landing stay delivered.

    None is returned when the run is not acceptance-eligible at all — no stored
    review, or a review that is incomplete or carrying a blocking finding —
    because those runs are the coordinator's and this handler has
    nothing to add. A dict is returned whenever the run was eligible and an
    outcome was reached, so the sweep records why a refusal did not promote.
    """
    from reckon.crew.promotion_requests import judging_code_revision

    code_revision = judging_code_revision()
    pointer = {**pointer, **runs.read_dispatch_detail(pointer)}
    run_id = str(pointer.get("run_id") or "")
    project = str(pointer.get("project") or "")
    if not run_id or not project:
        return None
    head, tree = _review_head_and_tree(pointer)
    try:
        review, _reviewed_head = select_review_for_head(
            project, run_id, head, tree=tree
        )
    except (OSError, ValueError):
        review = None
    if not _review_accepts_promotion(review):
        return None
    checkout_value = str(pointer.get("repo") or "").strip()
    checkout = Path(checkout_value).expanduser() if checkout_value else None
    gate_check, commits = _recorded_gate_passed(pointer)
    view_at_read = _acceptance_input_view(
        pointer, head, tree, review, gate_check, commits
    )
    inputs = _inputs_digest(view_at_read)
    from reckon.crew import review_landing

    implementation = (
        str(pointer.get("role") or (pointer.get("node") or {}).get("role") or "")
        == "implement"
    )
    try:
        manual_reason = (
            review_landing.manual_landing_reason(pointer) if implementation else ""
        )
    except (OSError, ValueError) as exc:
        manual_reason = f"the plan's landing decision could not be read: {exc}"
    refusal_key = [inputs, _acceptance_remote_inputs(checkout, commits), manual_reason]
    memo_path = runs.run_dir(run_id) / "acceptance-refusal.json"
    try:
        memo = json.loads(memo_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        memo = None
    if (
        isinstance(memo, dict)
        and memo.get("code_revision") == code_revision
        and memo.get("inputs") == refusal_key
        and isinstance(memo.get("refusal"), dict)
        and memo["refusal"].get("accepted") is False
    ):
        return {**memo["refusal"], "unchanged": True}

    def refuse(result: dict[str, Any]) -> dict[str, Any]:
        result = {**result, "code_revision": code_revision}
        # A cache that cannot be written costs another judgement, not a
        # different acceptance verdict.
        with suppress(OSError):
            runs._write_json(
                memo_path,
                {
                    "inputs": refusal_key,
                    "refusal": result,
                    "code_revision": code_revision,
                },
            )
        if implementation and not result.get("held"):
            review_landing.record_refusal(
                pointer,
                head,
                str(result.get("reason") or "landing refused"),
                command=str((gate_check or {}).get("command") or ""),
            )
        return result

    # A coordinator's hold defers the promotion however clean the review reads:
    # the acceptance sweep is the automatic door, and the coordinator holding
    # the run is exactly the reader it must not overtake.
    hold_reason = delivery_hold_reason(pointer, head)
    if hold_reason:
        return refuse(
            {
                "run_id": run_id,
                "accepted": False,
                "reason": f"the run is held from automatic promotion — {hold_reason}",
                "held": True,
            }
        )
    if manual_reason:
        return refuse({"run_id": run_id, "accepted": False, "reason": manual_reason})
    if checkout is None or not checkout.is_dir():
        return refuse(
            {
                "run_id": run_id,
                "accepted": False,
                "reason": "the run names no repository to verify the merged gate against",
            }
        )
    if gate_check is None:
        return refuse(
            {
                "run_id": run_id,
                "accepted": False,
                "reason": "the run records no passing gate to re-run at the merged head",
            }
        )
    # Read the remote before deciding whether this run needs a merge. An
    # unreadable remote cannot establish publication, so it refuses acceptance.
    # An implementation missing there is verified on a merge candidate rather
    # than on primary, which does not yet carry the delivered change.
    missing, remote_refusal = _commits_missing_from(checkout, commits)
    if remote_refusal is not None:
        return refuse(
            {
                "run_id": run_id,
                "accepted": False,
                "reason": _remote_unreadable_reason(remote_refusal, commits),
                "remote_cause": remote_refusal.get("cause"),
            }
        )
    if missing and not implementation:
        return refuse(
            {
                "run_id": run_id,
                "accepted": False,
                "reason": (
                    "the run's commits are not on the primary branch yet; a "
                    "coordinator merges it: " + ", ".join(sha[:12] for sha in missing)
                ),
                "unmerged_commits": list(missing),
            }
        )
    from reckon.crew import promotion as promotion_module

    worktree = str(pointer.get("worktree") or "").strip()
    automatic_land = bool(missing and implementation)
    from .recovery_memo import _gate_log_replay_snapshot, _record_gate_log_replay

    replay_input = _gate_log_replay_snapshot(
        run_id, str(gate_check.get("log_path") or "")
    )
    if automatic_land:
        from reckon.crew import merge

        try:
            report = review_landing.prepare_landing(pointer, head, gate_check, config)
        except (CrewError, OSError, ValueError, merge.MergeError) as exc:
            return refuse({"run_id": run_id, "accepted": False, "reason": str(exc)})
    else:
        report = promotion_module.rerun_gate_at_integrated_revision(
            repository=checkout,
            gate_check=gate_check,
            base_verdict="passed",
            integrated_revision="HEAD",
            worktree_roots=(worktree,) if worktree else (),
        )
    if report.get("integrated_verdict") in {"passed", "failed"}:
        _record_gate_log_replay(run_id, replay_input)
    # The landing pass and this acceptance read one verdict: a gate excused as
    # measured elsewhere is accepted by both, and both name why. Applying the
    # excuse here covers acceptance's own re-run branch, which reaches the gate
    # through the promotion module rather than the landing measure.
    report = review_landing.excuse_gate_report(pointer, report)
    gate_refusal = review_landing.gate_report_refusal(report)
    if gate_refusal:
        return refuse(
            {
                "run_id": run_id,
                "accepted": False,
                "reason": gate_refusal,
                "gate_report": report,
            }
        )
    landing_result = {}
    try:
        with promotion_module._promotion_host_lease(run_id):
            # Manifest-backed runs are live deliveries. Reconstructed records
            # supplied directly without a manifest keep complete's own resolver.
            # A landing that settled the run while this attempt measured its
            # gate has retired the pointer, so the run is read from the
            # promotion it left and settles as landed rather than refused for
            # the record the landing has already written elsewhere.
            try:
                current = (
                    runs.read_pointer(run_id)
                    if pointer.get("manifest_path")
                    else pointer
                )
            except (CrewError, OSError):
                landed = _landed_while_attempting(project, run_id, checkout)
                if landed is not None:
                    return landed
                raise
            current = {**current, **runs.read_dispatch_detail(current)}
            from .recovery_memo import _classification_input_tick
            from .recovery_review_dispatch import _resolve_review_head_and_tree

            # A sweep's review snapshot predates the judgement. Re-read its
            # inputs under the lease rather than reusing that tick's answer.
            with _classification_input_tick():
                current_head, current_tree = (
                    _resolve_review_head_and_tree(current)
                    if pointer.get("manifest_path")
                    else _review_head_and_tree(current)
                )
                current_review, _ = select_review_for_head(
                    project, run_id, current_head, tree=current_tree
                )
                current_gate, current_commits = _recorded_gate_passed(current)
                current_view = _acceptance_input_view(
                    current,
                    current_head,
                    current_tree,
                    current_review,
                    current_gate,
                    current_commits,
                )
                if inputs != _inputs_digest(current_view):
                    return _judge_again_on_moved_inputs(
                        run_id, view_at_read, current_view
                    )
            _reset_inputs_moved(run_id)
            if implementation and review_landing.manual_landing_reason(current):
                return refuse(
                    {
                        "run_id": run_id,
                        "accepted": False,
                        "reason": "the plan now reserves landing for its coordinator",
                    }
                )
            if automatic_land:
                from reckon.crew import pending_landing, queue_landing

                pending_landing.write_pending(
                    run_id,
                    project,
                    pointer={**current, "automatic_landing_gate": dict(gate_check)},
                    head=head,
                )
                if not pending_landing._record_path(run_id).is_file():
                    return refuse(
                        {
                            "run_id": run_id,
                            "accepted": False,
                            "reason": "the pending landing record could not be written",
                        }
                    )
            result = promotion_module.complete(
                run_id,
                gate="passed",
                gate_check=gate_check,
                root=checkout,
                promoted_by="review-acceptance",
                **(
                    {"no_impl_change": queue_landing.LANDING_BEAT_REASON}
                    if automatic_land
                    else {}
                ),
            )
            if automatic_land:
                from reckon.crew_run_commands import _land_a_promoted_run

                landing_result, _code = _land_a_promoted_run(
                    result,
                    run_id=run_id,
                    gate="passed",
                    checkout_path=checkout,
                    pointer=pointer,
                    gate_check=gate_check,
                )
                report = landing_result.get("gate_report") or report
                if not landing_result.get("merged"):
                    return {
                        **landing_result,
                        "accepted": False,
                        "promoted": True,
                        "reason": str(
                            (landing_result.get("steps", {}).get("land") or {}).get(
                                "error"
                            )
                            or landing_result.get("error")
                            or "the pending landing did not merge"
                        ),
                        "gate_report": report,
                    }
                beat_refusal = review_landing.finish_landing(pointer, run_id)
                if beat_refusal:
                    landing_result["landing_beat_refusal"] = beat_refusal
    except (CrewError, OSError) as refusal:
        return {
            "run_id": run_id,
            "accepted": False,
            "reason": str(refusal),
            "gate_report": report,
        }
    # Read only once the promotion has happened: a deferral written before it
    # would mark a finding deferred on a run the promotion then refused.
    #
    # The findings are recorded as deferred, by the writer the landing pass
    # uses, because a run promoted here and a run landed there are one run
    # arriving by two paths. An exemption written here would close a finding
    # that path leaves open work, so which path promoted a run would decide
    # whether its unreviewed findings were still owed.
    from reckon.crew import review_dispositions

    deferred: list[int] = []
    deferral_refusal = ""
    try:
        deferred = review_dispositions.record_landed_deferrals(
            project, run_id, reviewed_head_sha=head or None
        )
    except (OSError, ValueError) as refusal:
        deferral_refusal = (
            "the run was promoted but its review's non-blocking findings could "
            f"not be recorded as deferred: {refusal}"
        )
    return {
        "run_id": run_id,
        **landing_result,
        "accepted": True,
        "promoted": True,
        "review": {
            "total": review.get("total") if review else None,
            "blocking_findings": 0,
            "deferred_findings": len(deferred),
        },
        **({"deferral_refusal": deferral_refusal} if deferral_refusal else {}),
        **(
            {"owed_floor_repair": result["owed_floor_repair"]}
            if result.get("owed_floor_repair")
            else {}
        ),
        "gate_report": report,
        "ledger": {
            "path": str(result.get("ledger_path") or ""),
            "promoted_by": (
                str((result.get("record") or {}).get("promoted_by") or "")
                if isinstance(result.get("record"), Mapping)
                else "review-acceptance"
            ),
        },
    }


REVIEW_SELF_READY = "ready"
REVIEW_SELF_WAITING = "waiting"

#: The phases a run's pointer carries before any worker has been spawned for
#: it: a request waiting for a lane slot, one waiting on an upstream landing,
#: one the launcher has claimed but not yet started, and one a coordinator
#: paused in the queue. A review in one of them has produced nothing, so its
#: own promotion is not yet owed.
_PRE_LAUNCH_PHASES = frozenset({"queued", "awaiting-upstream", "starting", "held"})
REVIEW_SELF_REFUSED = "refused"

#: The opening words of the refusal a review run's own promotion carries when
#: the run ended without storing its record. Promotion can never succeed for
#: such a run, so a duty reader matches these words to offer the discard that
#: retires it rather than a promotion that will be refused again.
REVIEW_RECORD_MISSING = "the review run stored no readable record"


def _identity_signature(path: Path) -> tuple[Any, ...]:
    """The stat identity of ``path``, or its absence, without raising.

    A record the search looks for is normally absent on the pass that refuses
    the review, and its absence is as much part of the identity as its content:
    a file that appears must change the identity, so ``("absent",)`` is a value
    here rather than a missing one.
    """
    from reckon import file_memo

    try:
        return file_memo.file_signature(path)
    except OSError:
        return ("absent",)


def _directory_signature(directory: Path) -> tuple[Any, ...]:
    """The identity of every entry of ``directory``, or its absence.

    A plan review's record is the newest delivered report under a directory
    named for its run, so the directory's own entries are what the search
    reads and what a later delivery changes.
    """
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return ("absent",)
    return tuple((entry.name, _identity_signature(entry)) for entry in entries)


def _review_self_signature(
    pointer: Mapping[str, Any] | None, project: str = ""
) -> tuple[Any, ...] | None:
    """The identity of everything a review's delivery search reads.

    A review run that ended without storing its record changes none of the
    inputs the search reads *from the review run itself*, so the pointer and
    run directory are part of this identity. They are not enough on their own:
    the record the search looks for is filed under the run that was reviewed —
    a head-keyed path in that run's ``review-records`` directory, or a path in
    the crew review store — and filing it there moves neither the review's
    pointer nor its run directory. Keyed on those two alone, the answer
    "no record" was returned forever after the reviewer finally stored one.
    So every candidate path the search would read is part of the identity too,
    absent ones included, and a plan review's report directory is read the same
    way. ``None`` when the run cannot be identified at all, which leaves the
    caller reading uncached.
    """
    if pointer is None:
        return None
    run_id = str(pointer.get("run_id") or "")
    if not run_id:
        return None
    project = project or str(pointer.get("project") or "")
    parts: list[Any] = [
        run_id,
        _identity_signature(runs.pointer_path(run_id)),
        _identity_signature(Path(runs.run_dir(run_id))),
    ]
    plan_slug = _plan_review_pointer_slug(pointer)
    if plan_slug:
        from reckon.crew import plan_review

        directory = Path(
            plan_review.review_report_directory(project, plan_slug, run_id)
        )
        parts.append(("plan-report", _identity_signature(directory)))
        parts.append(("plan-report-entries", _directory_signature(directory)))
    else:
        from .recovery_review_delivery import _review_store_record_paths

        try:
            candidates = _review_store_record_paths(pointer, project)
        except (CrewError, OSError, ValueError):
            candidates = []
        parts.extend(
            (str(candidate), _identity_signature(candidate)) for candidate in candidates
        )
    return tuple(parts)


def _delivered_once(
    kind: str,
    signature: tuple[Any, ...] | None,
    read: Callable[[], Any],
) -> Any:
    """Read a review's delivered record once per identity it was searched at.

    A review that has ended and stored nothing keeps delivering nothing until
    something the search reads moves, so the search that establishes the
    absence is shared across the sweeps that read it: the first pass pays for
    it and every pass at the same identity reads what it found. The identity
    carries the paths the search itself would read, so a record filed after a
    pass looked is a new identity and the next pass reads it.
    """
    if signature is None:
        return read()
    from reckon import file_memo

    return file_memo.memoized_key(f"review_self_delivered_{kind}", signature, read)


#: Refusal identities whose line the station has already written. A refusal is
#: reported from the durable promotion receipt the drain leaves, which every
#: later sweep reads again, so without this the station logs the same unchanged
#: refusal on every pass. Sized for the station's own lifetime and bounded so a
#: long one cannot grow it without limit.
_REPORTED_REFUSALS: OrderedDict[tuple[Any, ...], None] = OrderedDict()
_REPORTED_REFUSALS_LOCK = threading.Lock()
_REPORTED_REFUSALS_LIMIT = 4096


def _mark_refusal_reported(signature: tuple[Any, ...]) -> bool:
    """Whether this pass is the one that reports the refusal at ``signature``.

    True the first time a refusal at an identity is put in a sweep report and
    False for every later pass over the same pointer and run directory, so the
    station writes one run-failure line per refusal rather than one per sweep.
    The claim is per process: a restarted station reports a still refused run
    once more, which is right, because its log went with it.
    """
    with _REPORTED_REFUSALS_LOCK:
        if signature in _REPORTED_REFUSALS:
            _REPORTED_REFUSALS.move_to_end(signature)
            return False
        _REPORTED_REFUSALS[signature] = None
        while len(_REPORTED_REFUSALS) > _REPORTED_REFUSALS_LIMIT:
            _REPORTED_REFUSALS.popitem(last=False)
        return True


def _retire_promoted_pointer(pointer: Mapping[str, Any]) -> str:
    """Answer what the sweep does with a pointer a promotion recorded.

    A review whose promotion is already on its ledger row has nothing left to
    promote, so the only work its pointer carries is its own retirement. The
    promotion marks the pointer when it cannot remove it, either because the
    worker still runs or because the worker rewrote the pointer under it. The
    marked pointer is removed here once no process owns it, and no promotion
    request is filed for a row the ledger already records. A live process keeps
    its pointer: the mark says the promotion happened, not that the pointer is
    the sweep's to delete.

    ``retired`` means the pointer is gone, ``waiting`` that a live process still
    owns it, and ``unmarked`` that the ordinary review path applies.
    """
    from reckon.crew.promotion import PROMOTED_POINTER_MARK

    run_id = str(pointer.get("run_id") or "")
    if not run_id:
        return "unmarked"
    with runs._pointer_lock(run_id):
        try:
            current = runs.read_pointer(run_id)
        except (CrewError, OSError, ValueError):
            return "unmarked"
        if not current.get(PROMOTED_POINTER_MARK):
            return "unmarked"
        if record_process_alive(current) is True:
            return "waiting"
        try:
            runs.pointer_path(run_id).unlink(missing_ok=True)
        except OSError:
            return "waiting"
        return "retired"


def _claims_refusal(run_id: str) -> bool:
    """Whether a refused ``review-self`` receipt is this pass's to report.

    The receipt the drain leaves is read by the review pass and again by the
    collection that reports the promotions this sweep handed off, so one
    unchanged refusal would be logged twice. Both claim the same identity
    through :func:`_mark_refusal_reported`; the first claim reports and the
    second stays silent. A run whose pointer cannot be read has no identity to
    claim, so it is reported rather than dropped.
    """
    try:
        pointer = runs.read_pointer(run_id)
    except (CrewError, OSError, ValueError):
        return True
    signature = _review_self_signature(pointer)
    if signature is None:
        return True
    return _mark_refusal_reported(signature)


def _settled_self_refusal(run_id: str, reason: str) -> str | None:
    """The durable refusal this review run's promotion request already carries.

    The drain records a refused ``review-self`` request as a terminal receipt,
    and the sweep's report is where the station logs it. Reading it here keeps
    the line tied to the refusal the drain actually made, and returning it only
    when it names the same reason this pass reads keeps a run that has since
    moved from being reported under its older refusal.
    """
    if not run_id or not reason:
        return None
    from reckon.crew import promotion_requests

    try:
        receipt = promotion_requests.read_promotion(run_id)
    except (CrewError, OSError, ValueError):
        return None
    if receipt.get("phase") != promotion_requests.REFUSED:
        return None
    error = str(receipt.get("error") or "")
    return error if error == reason else None


def _plan_review_delivery(
    record: Mapping[str, Any], project: str
) -> Mapping[str, Any] | None:
    """The delivered report a plan review left, read where promotion joins it.

    A plan review's report directory is named for the composed review id, so
    the crew run that produced it does not name the record. The directory's
    ``dispatch.json`` is the join between the two, and promotion already
    resolves a promoting plan review through it. Reading that same join here
    keeps this reader and the store step from disagreeing about where a plan
    review's record is.
    """
    from reckon.crew import promotion_checks

    plan_slug = _plan_review_pointer_slug(record)
    run_id = str(record.get("run_id") or "")
    if not (plan_slug and run_id):
        return None
    return promotion_checks._delivered_plan_review_for_run(project, plan_slug, run_id)


def _current_attempt_exit_receipt(
    pointer: Mapping[str, Any],
) -> dict[str, Any] | None:
    """The exit receipt recorded for the attempt the run is currently on.

    A supervisor records an attempt's end twice: the immutable
    ``attempt-N-exit.json`` receipt and the canonical ``exit.json`` it exposes
    beside the current worker record. The canonical file is the one a later
    writer can remove, and a finished run whose only remaining receipt is the
    attempt's has recorded its end just the same. The attempt is the one the
    run's own attempt record names, so a receipt left by an attempt the run has
    moved past is not read as this attempt's ending, and the receipt must name
    this run rather than another one sharing the directory.
    """
    attempt = _current_attempt_number(pointer)
    if attempt is None:
        recorded = pointer.get("attempt")
        if isinstance(recorded, int) and not isinstance(recorded, bool):
            attempt = recorded
        elif isinstance(recorded, str) and recorded.isdigit():
            attempt = int(recorded)
    if attempt is None:
        return None
    receipt = _run_exit_record(
        pointer, f"attempt-{attempt}-exit.json", require_run_id=True
    )
    if receipt is None:
        return None
    stamped = receipt.get("attempt")
    if stamped is not None and stamped != attempt:
        return None
    return receipt


def review_self_state(
    pointer: Mapping[str, Any],
) -> tuple[str, str, Path | None]:
    """Whether a review run's own promotion is ready, still coming, or lost.

    A review stores its record while it is still working, so "the record is not
    there yet" is the ordinary state of a live reviewer and not a finding
    against it. Only a run that has ended without storing a record has nothing
    left to deliver. That distinction is what stops an early request from being
    refused while the reviewer still owes the record, and what refuses the same
    request once the reviewer has ended.

    ``("ready", "", record_path)`` means the promotion may proceed.
    ``("waiting", reason, None)`` means the run is still producing the record,
    so a request waits instead of being drained or refused.
    ``("refused", reason, None)`` means nothing further will arrive, so the
    request is refused naming the condition that failed.
    """
    project = str(pointer.get("project") or "")
    manifest_path = Path(str(pointer.get("manifest_path") or ""))
    # A manifest that is present and cannot be parsed will not turn into a
    # verdict by waiting, but the record is the deliverable a review is judged
    # on: a run whose record delivers is ready whatever its manifest says. Every
    # other unreadable-manifest run keeps the wait it has today, so a manifest a
    # worker is still writing is not refused mid-write.
    if _complete_manifest_write_time(manifest_path) is None and not (
        _manifest_cannot_be_read(manifest_path) and review_record_delivered(pointer)
    ):
        return (
            REVIEW_SELF_WAITING,
            (
                "the review run's manifest does not read complete, so its "
                "verdict has not been written"
            ),
            None,
        )
    # A live worker owns the run and is still producing the record this
    # promotion reads, so the request waits rather than deleting its pointer.
    if record_process_alive(pointer) is True:
        return (
            REVIEW_SELF_WAITING,
            "the review run's worker is still alive",
            None,
        )
    # The supervisor records its exit in the run directory before it ends, so
    # its exit record is the run's receipt that both processes have stopped.
    # It writes the immutable attempt receipt first and exposes it as the
    # canonical file, so a run whose canonical receipt has since been removed
    # is still ended when its attempt's own receipt names it.
    ended = _run_exit_record(pointer) is not None or (
        _current_attempt_exit_receipt(pointer) is not None
    )
    if not ended:
        return (
            REVIEW_SELF_WAITING,
            (
                "the review run's supervisor has recorded no exit, so the run "
                "has not ended"
            ),
            None,
        )
    from reckon.crew import review_landing
    from reckon.crew.recovery_review_delivery import _report_review_delivery

    try:
        manual_reason = review_landing.manual_landing_reason(pointer)
        if manual_reason:
            return REVIEW_SELF_REFUSED, manual_reason, None
        report = _report_review_delivery(pointer)
    except (CrewError, OSError, ValueError) as refusal:
        return REVIEW_SELF_REFUSED, str(refusal), None
    if report is not None:
        return REVIEW_SELF_READY, "", Path(report["path"])
    # A run review's delivery is identified by the head it was dispatched to
    # read, and a record of an earlier round is not this run's verdict.
    declares = _declared_head_keyed_record(pointer, project)
    if _is_run_review_node(pointer) and declares is None:
        return (
            REVIEW_SELF_REFUSED,
            (
                "the review run declares no head-keyed record path, so the "
                "head it was dispatched to read is unnamed; its record cannot "
                "be told from an earlier round's"
            ),
            None,
        )
    # A review that has ended changes nothing about itself until its pointer or
    # its run directory moves, so the record search below is shared across the
    # sweeps that read it at one identity rather than repeated each pass.
    signature = _review_self_signature(pointer, project)
    plan_slug = _plan_review_pointer_slug(pointer)
    if plan_slug:
        # A plan review's record is the report it wrote under the composed
        # directory its brief named, so it is read through the join the store
        # step uses rather than through a run-review's head-keyed path.
        delivered = _delivered_once(
            "plan", signature, lambda: _plan_review_delivery(pointer, project)
        )
        if delivered is None:
            from reckon.crew import plan_review

            root = plan_review._plan_review_report_root(project, plan_slug)
            return (
                REVIEW_SELF_REFUSED,
                (
                    f"{REVIEW_RECORD_MISSING} for the plan it "
                    f"read: no delivered report under {root} names it, so it "
                    "has nothing a coordinator would not add"
                ),
                None,
            )
        return REVIEW_SELF_READY, "", Path(str(delivered.get("report_path") or ""))
    stored = _delivered_once(
        "run", signature, lambda: _delivered_review_record(pointer, project)
    )
    if stored is None:
        named = f" for head {declares[1]}" if declares is not None else ""
        return (
            REVIEW_SELF_REFUSED,
            (
                f"{REVIEW_RECORD_MISSING}{named} for the run "
                "it read, so it has nothing a coordinator would not add"
            ),
            None,
        )
    return REVIEW_SELF_READY, "", stored[1]


def promote_review_run_itself(
    pointer: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Promote a completed review run itself, once its record is stored.

    A review run's whole deliverable is the record it writes for the run it
    reads, so nothing a coordinator would add stands between that record
    landing and the run's own promotion. Once its manifest reads complete, its
    worker and supervisor have exited, and the record it was dispatched to
    store parses, the run is promoted with ``promoted_by: review-self`` on its
    ledger row and its live pointer is deleted, so the run no longer counts as
    unreconciled at dispatch. The reviewed run is untouched: acceptance of it
    stays scoped to merged runs, so this branch adds an act rather than
    widening that one.

    This runs for review-role pointers only, and it promotes the review run
    itself and never dispatches a review of it, so no chain of reviews of
    reviews can start. The reflex's skip of every review node stays in force
    for acceptance and for review dispatch. A review run whose manifest is not
    complete, whose worker is still alive, or whose supervisor has not
    recorded an exit is still producing that record, so it is reported as
    waiting and its pointer keeps its working phase. One that has ended
    without a readable record is refused, naming the missing record.

    ``None`` is returned for a run that is not a review run at all, because an
    ordinary or implement run is never promoted by this path. A dict is
    returned whenever a review run was considered, so the sweep records why an
    unpromoted review is still waiting.
    """
    if not _is_review_run(pointer):
        return None
    run_id = str(pointer.get("run_id") or "")
    if not run_id:
        return None
    state, reason, record_path = review_self_state(pointer)
    if state != REVIEW_SELF_READY:
        # A run still producing its record has not failed: the caller keeps the
        # request waiting rather than refusing it and losing the run's only
        # promotion path.
        return {
            "run_id": run_id,
            "promoted": False,
            "waiting": state == REVIEW_SELF_WAITING,
            "reason": reason,
        }
    from reckon.crew import promotion as promotion_module

    checkout_value = str(pointer.get("repo") or "").strip()
    checkout = Path(checkout_value).expanduser() if checkout_value else None
    root = checkout if (checkout is not None and checkout.is_dir()) else None
    try:
        result = promotion_module.complete(
            run_id,
            gate="not-run",
            root=root,
            promoted_by="review-self",
        )
    except (CrewError, OSError) as refusal:
        if isinstance(refusal, CrewError) and not runs.pointer_path(run_id).exists():
            raise
        return {
            "run_id": run_id,
            "promoted": False,
            "reason": str(refusal),
            "record_path": str(record_path),
        }
    return {
        "run_id": run_id,
        "promoted": True,
        "promoted_by": "review-self",
        "record_path": str(record_path),
        "ledger": {
            "path": str(result.get("ledger_path") or ""),
            "promoted_by": (
                str((result.get("record") or {}).get("promoted_by") or "")
                if isinstance(result.get("record"), Mapping)
                else "review-self"
            ),
        },
    }


def _live_repair_attempt(pointer: Mapping[str, Any]) -> str:
    """The repair run standing for this run's round, or "" when none is live.

    A round is recorded on the run it repairs, and its attempt is the run the
    composer dispatched. It is live while that run's pointer stands and the
    attempt has written no exit record: a repair that ended has either committed
    and moved the reviewed head past the stored review, or given up, and the
    sweep's repair pass settles either. Nothing here probes the process, because
    a repair launched but not yet running is exactly the state in which
    promoting the reviewed head reserves a merge against a change about to
    arrive.
    """
    from .recovery_review_dispatch import (
        REPAIR_DISPATCH_FIELD,
        REPAIR_ROUND_OPENING_STATUSES,
    )

    recorded = pointer.get(REPAIR_DISPATCH_FIELD)
    if not isinstance(recorded, Mapping):
        return ""
    if str(recorded.get("status") or "") not in REPAIR_ROUND_OPENING_STATUSES:
        return ""
    repair_run_id = str(recorded.get("run_id") or "")
    if not repair_run_id:
        return ""
    if not runs.pointer_path(repair_run_id).exists():
        return ""
    try:
        repair = runs.read_pointer(repair_run_id)
    except CrewError:
        return ""
    if _run_exit_record(repair) is not None:
        return ""
    return repair_run_id


def _judge_moved_inputs_again(
    run_id: str, receipt: Mapping[str, Any], *, config: Mapping[str, Any] | None
) -> bool:
    """Re-queue a run refused only because its inputs moved under the judgement.

    The refusal is terminal as the queue records it — a later request for the
    same run returns that receipt unchanged, so nothing ever judges the run
    against the inputs that replaced the ones it refused. The run asked to be
    judged again when it kept attempts in hand, and this is the sweep taking it
    up: a new request puts the run back in front of the drain, which judges it
    against the inputs it now has, promoting it if they pass and refusing it on
    from them if they do not.

    Three things keep this from becoming a retry loop of its own. The receipt
    says whether an attempt is still in budget, so a run that keeps moving is
    reported instead. A live repair attempt stands the retry down, because the
    repair is what moves the head and this promotion would race it. And a
    pointer that has gone has nothing left to judge.
    """
    from reckon.crew.promotion_requests import request_promotion

    result = receipt.get("result")
    result = result if isinstance(result, Mapping) else {}
    if not result.get("retry"):
        return False
    if not runs.pointer_path(run_id).exists():
        return False
    try:
        pointer = runs.read_pointer(run_id)
    except CrewError:
        return False
    if _live_repair_attempt(pointer):
        return False
    try:
        request_promotion(
            run_id, kind="acceptance", options={"config": config}, retry=True
        )
    except (CrewError, OSError, ValueError):
        return False
    return True


def dispatch_awaiting_reviews(
    *,
    project: str | None = None,
    config: Mapping[str, Any] | None = None,
    launcher: Callable[..., Any] | None = None,
    session: str | None = None,
    pointers: Sequence[Mapping[str, Any]] | None = None,
    promotions: Any = None,
) -> dict[str, Any]:
    """Dispatch the review every scoring run composes, and report each outcome.

    This is the reflex's entry point: called on a sweep, it is what makes a run
    entering scoring dispatch its own review without anyone issuing the
    ``reckon crew dispatch`` a coordinator would otherwise have to retype. A
    run whose review is already stored or already in flight is left alone, so
    the sweep is idempotent and the negative half of the property holds — a
    reflex that re-fires would manufacture runs rather than reviews.

    The same sweep carries the accepting branch: a promotable run whose stored
    review is clean and whose recorded gate still passes at the merged head is
    promoted here, with no coordinator command in between. A run that is not
    acceptance-eligible is left for its coordinator exactly as before.

    ``session`` names the sweeping session, and only runs whose pointer records
    that ownership: its lane and its member belong to the coordinator that
    chose them. Left unset it is resolved from the follower registration this
    process holds, so a sweep inside a follower is confined to its own session
    without the caller having to declare it.

    ``promotions`` hands each promotion and acceptance to a worker of its own
    instead of running it in this thread. A promotion takes minutes, so a sweep
    that ran them one after another held every review it owed behind them. The
    reviews are dispatched in the pass over the runs; the promotions are handed
    over only once that pass is done, so no promotion can complete before the
    reviews this sweep owed are dispatched. ``None`` keeps the older behaviour
    of running each promotion at the point the run is read, which is what a
    caller that wants one run's outcome in the returned report asks for.
    """
    # Deferred: promotion imports the checks this module's own callers load, so
    # the module is bound where the sweep runs rather than at import time.
    from reckon.crew import promotion as promotion_module

    reports: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    vanished: list[dict[str, Any]] = []
    dispatched: list[str] = []
    refused: list[dict[str, Any]] = []
    accepted: list[str] = []
    self_promoted: list[str] = []
    review_self_refused: list[dict[str, Any]] = []
    review_self_waiting: list[dict[str, Any]] = []
    awaiting_lane: list[str] = []
    lane_paused: list[str] = []
    repaired: list[str] = []
    repair_held: list[dict[str, Any]] = []
    in_flight: list[dict[str, Any]] = []
    handed: list[tuple[str, str, Callable[[], dict[str, Any] | None]]] = []
    requested: list[str] = []

    def _run_job(
        run_id: str, job: Callable[[], dict[str, Any] | None]
    ) -> dict[str, Any]:
        """Run one promotion or acceptance and name its outcome.

        The exception is classified where it is raised, because a pointer that
        has gone since it was read tells a vanished run from one that failed.
        """
        try:
            return {"run_id": run_id, "result": job()}
        except Exception as exc:  # noqa: BLE001 - each run's turn is its own
            entry = {
                "run_id": run_id,
                "error": f"{type(exc).__name__}: {exc}",
            }
            if isinstance(exc, CrewError) and not runs.pointer_path(run_id).exists():
                return {"run_id": run_id, "vanished": entry}
            return {"run_id": run_id, "failed": entry}

    def _apply(kind: str, run_id: str, outcome: Mapping[str, Any]) -> None:
        if "vanished" in outcome:
            vanished.append(outcome["vanished"])
            return
        if "failed" in outcome:
            failed.append(outcome["failed"])
            return
        if outcome.get("in_flight"):
            in_flight.append(
                {
                    "run_id": run_id,
                    "kind": kind,
                    "reason": str(outcome.get("reason") or ""),
                }
            )
            return
        result = outcome.get("result")
        if result is None:
            return
        if kind == "review-self":
            if result.get("promoted"):
                self_promoted.append(str(result.get("run_id") or ""))
            elif result.get("waiting"):
                # The reviewer still owes its record, so nothing has been
                # refused and the run keeps its working phase.
                review_self_waiting.append(result)
            else:
                # A refused self-promotion is kept in its own list rather than
                # in ``reports``: that list is what a caller reads to find the
                # runs a review was composed or accepted for, and a review run
                # only ever promotes itself, so it is not a run awaiting review
                # and must not displace that reading.
                review_self_refused.append(result)
            return
        reports.append(result)
        if result.get("accepted"):
            accepted.append(str(result.get("run_id") or ""))

    def _hand_off(
        run_id: str, kind: str, job: Callable[[], dict[str, Any] | None]
    ) -> None:
        from reckon.crew.promotion_requests import PromotionRequests

        if isinstance(promotions, PromotionRequests):
            handed.append((run_id, kind, job))
            return
        if promotions is None:
            _apply(kind, run_id, _run_job(run_id, job))
            return
        handed.append((run_id, kind, job))

    sweeping = session if session is not None else _sweeping_session(project)
    live = list_live(project=project) if pointers is None else pointers
    # A review launch cut off before it spawned a worker leaves a pointer
    # standing over the head it claimed, and nothing in the compose pass below
    # ever reaches it as a run awaiting review. Retire those first, so the head
    # they held is free for the review this sweep may compose and a reader finds
    # why the pointer went. The pass reads the same snapshot the sweep holds.
    withheld: list[dict[str, Any]] = []
    if project:
        from reckon.crew.recovery_review_dispatch import retire_withheld_reviews

        withheld = retire_withheld_reviews(project, pointers=live)
        retired_ids = {str(row.get("run_id") or "") for row in withheld}
        live = [
            pointer
            for pointer in live
            if str(pointer.get("run_id") or "") not in retired_ids
        ]
    for pointer in runs._tick_pointers(live):
        if (
            str(pointer.get("project") or "")
            and project
            and str(pointer.get("project")) != project
        ):
            continue
        if sweeping and str(pointer.get("session") or "") != sweeping:
            # Another session's run: its review is that session's to compose,
            # because only that coordinator chose its lane and its member.
            continue
        try:
            # Every review run is handled here and not by the compose and accept
            # passes below: a review run is never its own source run, because
            # counting one as a run awaiting review is what composes a review of a
            # review, and each link of that chain is a real dispatch against a real
            # member. A review run whose stored record is present promotes itself;
            # one that is not ready is left for its coordinator and is never
            # dispatched a review of.
            if _is_review_run(pointer):
                # Promotion can reconstruct a missing pointer from durable records;
                # a sweep acts only on the live run it was asked to handle.
                run_id = str(pointer.get("run_id") or "")
                runs.read_pointer(run_id)
                # A review whose promotion is recorded has nothing left to
                # promote. Its pointer is the promotion's mark or its worker's
                # own record, and the only question left is whether the sweep
                # may take it: it may once no process owns it.
                retirement = _retire_promoted_pointer(pointer)
                if retirement == "retired":
                    continue
                if retirement == "waiting":
                    review_self_waiting.append(
                        {
                            "run_id": run_id,
                            "promoted": True,
                            "waiting": True,
                            "reason": (
                                "the review's promotion is recorded and its "
                                "worker is still running, so its pointer is left "
                                "for the pass after that worker exits"
                            ),
                        }
                    )
                    continue
                # A reviewer that is still running is not owed a request:
                # requesting now is what moved a working pointer to
                # promotion-requested and then refused it for a record that had
                # not been written yet. The request is made on a later pass,
                # once the reviewer has ended. One that ended without a record
                # is requested, so its refusal reaches the coordinator.
                #
                # A review not yet launched is not owed one either: it has no
                # process to read as alive, so it fell through to the request,
                # which moved a queued pointer to promotion-requested, where
                # admission never launches it.
                state, reason, _record = review_self_state(pointer)
                # A refusal the drain has already recorded is not retried: the
                # record search that produced it is shared across the sweeps at
                # one pointer and run directory, and the station logs the line
                # once rather than on every pass. A run whose pointer or run
                # directory moves reaches a new identity and is read again.
                settled = (
                    _settled_self_refusal(run_id, reason)
                    if state == REVIEW_SELF_REFUSED
                    else None
                )
                signature = (
                    _review_self_signature(pointer) if settled is not None else None
                )
                if settled is not None and signature is not None:
                    if _mark_refusal_reported(signature):
                        failed.append({"run_id": run_id, "error": settled})
                    continue
                not_launched = str(pointer.get("phase") or "") in _PRE_LAUNCH_PHASES
                if not_launched or (
                    record_process_alive(pointer) is True
                    and state == REVIEW_SELF_WAITING
                ):
                    if not_launched:
                        reason = (
                            f"the review run is {pointer.get('phase')} and has "
                            "not launched, so it has produced no record yet"
                        )
                    review_self_waiting.append(
                        {
                            "run_id": run_id,
                            "promoted": False,
                            "waiting": True,
                            "reason": reason,
                        }
                    )
                    continue
                _hand_off(
                    run_id,
                    "review-self",
                    lambda pointer=pointer: promote_review_run_itself(
                        pointer, config=config
                    ),
                )
                continue
            # A run resumed since its queued review was recorded carries a head the
            # review no longer speaks for; the queued attempt is withdrawn rather
            # than left standing against a revision the run has moved past.
            withdraw_superseded_review(pointer)
            scan = classify_pointer(
                pointer, **({"pointers": live} if pointers is not None else {})
            )
            if scan is not None and (
                scan["classification"] == "scoring"
                or delivered_under_blocked_reading(scan)
            ):
                # A run whose tier is none changes no runtime source, so promotion
                # lands it with the review gate standing down and records the tier
                # as the reason no review exists. Composing a review for it anyway
                # spends a member and a lane on a diff no reviewer is owed, so the
                # tier is resolved through promotion's own resolver and the skip is
                # recorded here rather than left as a silent absence.
                run_id = str(pointer.get("run_id") or "")
                remaining = review_settle_seconds_remaining(pointer)
                if remaining > 0:
                    # A run resumed within the settle window is still moving toward
                    # the head it will be reviewed at; composing now would read a
                    # revision the run is about to leave, so the sweep waits.
                    reason = (
                        "the run was resumed less than five minutes ago, so its "
                        "head has not settled; the reflex waits before reviewing it"
                    )
                    _record_review_dispatch(run_id, status="settling", reason=reason)
                    reports.append(
                        {
                            "run_id": run_id,
                            "dispatched": False,
                            "settling_seconds": int(remaining),
                            "reason": reason,
                        }
                    )
                    continue
                tier = _sweep_review_tier(pointer, scan.get("manifest_commits") or [])
                if tier == review_tiers.NONE:
                    reason = (
                        "the run changes no runtime source, so its review tier is "
                        "none; no review is dispatched and the merged-head gate "
                        "checks it instead"
                    )
                    _record_review_dispatch(run_id, status="skipped", reason=reason)
                    reports.append(
                        {
                            "run_id": run_id,
                            "dispatched": False,
                            "review_tier": review_tiers.NONE,
                            "reason": reason,
                        }
                    )
                else:
                    report = dispatch_review_for_run(
                        pointer, config=config, launcher=launcher
                    )
                    reports.append(report)
                    if report.get("dispatched"):
                        dispatched.append(str(report.get("review_run_id") or ""))
                    elif report.get("awaiting_lane"):
                        awaiting_lane.append(str(report.get("run_id") or ""))
                    elif report.get("error") == "lane-paused":
                        lane_paused.append(str(report.get("run_id") or ""))
                    elif report.get("refused"):
                        # The report itself, not a generator over it: a refusal list
                        # is read and serialized by whoever consumes the sweep, and a
                        # generator is neither readable nor JSON-serializable, so the
                        # refusal would be lost at exactly the moment a reader needs
                        # to know which lane was refused.
                        refused.append(report)
            # The accepting branch: a promotable run whose stored review is clean is
            # promoted here, without a coordinator command, once its own recorded
            # gate has passed and the gate still passes at the repository's merged
            # head. A run that is not acceptance-eligible returns None and is left
            # to its coordinator, and an eligible run whose acceptance was refused
            # is reported with its reason rather than silently skipped.
            if scan is not None and scan["classification"] == "promotable":
                # A repair attempt in flight is about to move the head this
                # promotion would land, so an attempt taken now would find its
                # own inputs changed under it by the run's own repair. The
                # attempt is the run's move, and the promotion waits for it.
                repair_run_id = _live_repair_attempt(pointer)
                if repair_run_id:
                    repair_held.append(
                        {
                            "run_id": str(pointer.get("run_id") or ""),
                            "repair_run_id": repair_run_id,
                            "reason": (
                                "a repair attempt of this run is live "
                                f"({repair_run_id}) and will move the head the "
                                "promotion would land, so the sweep attempts no "
                                "promotion for it"
                            ),
                        }
                    )
                else:
                    _hand_off(
                        str(pointer.get("run_id") or ""),
                        "acceptance",
                        lambda pointer=pointer: accept_clean_review(
                            pointer, config=config
                        ),
                    )
            # The repair pass, keyed on the stored review rather than on the run's
            # classification: a review carrying findings may leave the run reading
            # promotable, so gating this on ``scoring`` alone would leave a
            # finding-bearing round unrepaired. Its guards — role, identity,
            # liveness, record-only findings, and a pointer re-read at launch —
            # leave every run they do not apply to untouched, so sweeping the rest
            # of the fleet is unaffected.
            # A repair round starts only for a run that is not being promoted.
            # The two outcomes are exclusive by construction: promotion settles
            # a run's record and takes its pointer, and a round opened under a
            # promotion either writes that settled record or commits in a
            # worktree no landing path will read. The pointer cannot answer this
            # on its own, because a promotion from its first write to its
            # landing leaves the pointer looking untouched; the promotion's own
            # claim is what the door reads.
            holder = promotion_module.promotion_in_flight(
                str(pointer.get("run_id") or "")
            )
            if holder:
                repair_held.append(
                    {
                        "run_id": str(pointer.get("run_id") or ""),
                        "reason": (
                            "a promotion of this run has begun (" + holder + "), so "
                            "no floor repair round is opened for it: the run's "
                            "promotion names the work it lands over"
                        ),
                    }
                )
            else:
                repair_report = dispatch_repair_for_run(
                    pointer, config=config, launcher=launcher
                )
                if repair_report.get("dispatched"):
                    reports.append(repair_report)
                    repaired.append(str(repair_report.get("repair_run_id") or ""))
        except Exception as exc:  # noqa: BLE001 - isolate each run's whole turn
            run_id = str(pointer.get("run_id") or "")
            entry = {"run_id": run_id, "error": f"{type(exc).__name__}: {exc}"}
            if isinstance(exc, CrewError) and not runs.pointer_path(run_id).exists():
                vanished.append(entry)
            else:
                failed.append(entry)
    # The reviews this sweep owed are dispatched by now, so the promotions go
    # to their workers with nothing left waiting behind them. A run another
    # sweep is already promoting is reported in flight rather than promoted a
    # second time beside it.
    from reckon.crew.promotion_requests import PromotionRequests

    if isinstance(promotions, PromotionRequests):
        for run_id, kind, _job in handed:
            receipt = promotions.request(run_id, kind, config=config)
            if receipt.get("phase") in {"promotion-requested", "promotion-running"}:
                requested.append(run_id)
            elif receipt.get("phase") in {"promotion-failed", "promotion-refused"}:
                if kind == "acceptance" and _judge_moved_inputs_again(
                    run_id, receipt, config=config
                ):
                    # The refusal describes a state that no longer exists, so
                    # the run is judged again rather than reported as refused.
                    requested.append(run_id)
                    continue
                error = str(receipt.get("error") or "")
                if kind != "review-self" or _claims_refusal(run_id):
                    failed.append({"run_id": run_id, "error": error})
    elif promotions is not None and handed:
        for run_id, kind, job in handed:

            def _job(
                job: Callable[[], dict[str, Any] | None] = job,
                run_id: str = run_id,
                kind: str = kind,
            ) -> dict[str, Any]:
                # A worker starts after the pass that read the pointer, so the
                # run may have stopped being live in between — another run's
                # promotion can settle or remove it. Promotion is handed the
                # pointer it read, so without this read the sweep would act on
                # a run whose record has gone. It is the same judgement the
                # pass makes when the pointer cannot be read at all, made at
                # the moment the promotion would write.
                if kind == "review-self" and not runs.pointer_path(run_id).exists():
                    return {
                        "run_id": run_id,
                        "kind": kind,
                        "vanished": {
                            "run_id": run_id,
                            "error": (
                                "the run's pointer is gone since this sweep read "
                                "it, so there is no live run to promote"
                            ),
                        },
                    }
                return {**_run_job(run_id, job), "kind": kind}

            if not promotions.submit(run_id, _job):
                in_flight.append(
                    {
                        "run_id": run_id,
                        "kind": kind,
                        "reason": (
                            "another sweep is already promoting this run, so "
                            "this one leaves it to that promotion"
                        ),
                    }
                )
        for outcome in promotions.wait():
            _apply(
                str(outcome.get("kind") or ""),
                str(outcome.get("run_id") or ""),
                outcome,
            )
    return {
        "reports": reports,
        "failed": failed,
        "vanished": vanished,
        "dispatched": dispatched,
        "refused": refused,
        "accepted": accepted,
        "self_promoted": self_promoted,
        "in_flight": in_flight,
        "review_self_refused": review_self_refused,
        "review_self_waiting": review_self_waiting,
        "awaiting_lane": awaiting_lane,
        "lane_paused": lane_paused,
        "repaired": repaired,
        "repair_held": repair_held,
        "promotion_requested": requested,
        "reviews_withheld_retired": withheld,
    }


from .recovery_classification import (  # noqa: E402
    classify_pointer,
)
from .recovery_liveness import (  # noqa: E402
    _current_attempt_number,
    _run_exit_record,
)
from .recovery_review_delivery import (  # noqa: E402
    _complete_manifest_write_time,
    _declared_head_keyed_record,
    _delivered_review_record,
    _is_review_run,
    _is_run_review_node,
    _manifest_cannot_be_read,
    review_record_delivered,
)
from .recovery_repair_dispatch import (  # noqa: E402
    _sweep_review_tier,
    _sweeping_session,
    dispatch_repair_for_run,
)
from .recovery_review_dispatch import (  # noqa: E402
    _plan_review_pointer_slug,
    _record_review_dispatch,
    _review_head_and_tree,
    delivered_under_blocked_reading,
    dispatch_review_for_run,
    review_settle_seconds_remaining,
    withdraw_superseded_review,
)
from .recovery_review_subject import (  # noqa: E402
    _review_is_complete,
    select_review_for_head,
)
