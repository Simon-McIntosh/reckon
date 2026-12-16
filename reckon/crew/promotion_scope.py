from __future__ import annotations

# Imports below the definitions resolve sibling cycles after names are bound.
# ruff: noqa: E402
import difflib
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC
from pathlib import Path
from typing import Any

from reckon import (
    _store,
    ledger,
    shadow_reads,
)
from reckon._plan_html import _strip_tags, section_anchor, section_record_id
from reckon._timestamps import parse_iso, parse_utc
from reckon.crew.node import (
    STALL_BUDGET_MULTIPLE,
    WAITING_REQUEST_PHASES,
    CrewError,
    claim_disposition,
    parse_duration,
)
from reckon.crew.plan_review import RUN_COMMENT_PREFIX
from reckon.crew.recovery import _resolve_commit
from reckon.crew.reports import (
    _citation_tokens,
    parse_manifest,
    path_within_declared_scope,
)
from reckon.crew.review import review_path
from reckon.crew.routing import (
    _boundary_tree_roots,
    _git,
    _git_blob,
    _live_pointer_worktrees,
    _repository_tree_snapshot,
    _shadow_patch_retained,
    _shadow_worktree_records,
)
from reckon.crew.runs import (
    _claim_paths_share,
    _exclusive_write_pattern,
    _manifest_freshness,
    _shared_write_paths,
    _utc_now,
    drain,  # noqa: F401 - importable so a caller can substitute the fleet reading's drain
    list_live,
    run_dir,
)
from reckon.evidence import EXECUTABLE_SECTION_ROLES

_ZERO_COUNT = re.compile(r"0+")
_BRANCH_WRITES: ContextVar[dict | None] = ContextVar(
    "promotion_branch_writes", default=None
)
_BRANCH_WRITER_CHANGED = threading.Condition()


@contextmanager
def _branch_write_scope():
    """Hold a branch claim only between the first write and its commit."""
    if _BRANCH_WRITES.get() is not None:
        yield
        return
    token = _BRANCH_WRITES.set({})
    try:
        yield
    finally:
        _release_branch_write()
        _BRANCH_WRITES.reset(token)


def _branch_write_key(checkout: Path) -> str:
    from reckon.git_head import _common_git_directory, _git_directory

    directory = _git_directory(checkout)
    common, branch = checkout.resolve(), "HEAD"
    if directory is not None:
        common = directory.resolve()
        head = directory / "HEAD"
        if head.is_file():
            contents = head.read_text().strip()
            if contents.startswith("ref:"):
                common = _common_git_directory(directory).resolve()
                branch = contents
    return (
        "promotion-branch-"
        + hashlib.sha256(f"{common}\n{branch}".encode()).hexdigest()[:24]
    )


def _acquire_branch_write(checkout: Path | None) -> None:
    scope = _BRANCH_WRITES.get()
    if scope is None or checkout is None or scope.get("lease") is not None:
        return
    from reckon.crew.promotion import _PromotionLeaseRenewer
    from reckon.crew.promotion_requests import (
        PREPARATION_DONE,
        PROMOTION_STAGE,
        claim_promotion_lease,
    )

    release_preparation = PREPARATION_DONE.get()
    if release_preparation is not None:
        release_preparation()
    mark_stage = PROMOTION_STAGE.get()
    if mark_stage is not None:
        mark_stage("branch-wait")
    name = _branch_write_key(checkout)
    deadline = time.monotonic() + 300
    with _BRANCH_WRITER_CHANGED:
        while (lease := claim_promotion_lease(name)) is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CrewError(f"branch-writing lease remained held for {checkout}")
            _BRANCH_WRITER_CHANGED.wait(min(2.0, remaining))
    renewer = _PromotionLeaseRenewer(lease)
    renewer.start()
    scope.update(lease=lease, renewer=renewer)
    if mark_stage is not None:
        mark_stage("branch-write")


def _release_branch_write() -> None:
    scope = _BRANCH_WRITES.get()
    if not scope or scope.get("lease") is None:
        return
    from reckon.crew.promotion_requests import PROMOTION_STAGE, release_promotion_lease

    scope.pop("renewer").stop()
    with _BRANCH_WRITER_CHANGED:
        release_promotion_lease(scope.pop("lease"))
        _BRANCH_WRITER_CHANGED.notify_all()
    mark_stage = PROMOTION_STAGE.get()
    if mark_stage is not None:
        mark_stage("bookkeeping")


def _branch_plan_text_edits() -> dict:
    scope = _BRANCH_WRITES.get()
    return scope.setdefault("plan_text_edits", {}) if scope is not None else {}


def _manifest_cites_a_commit(
    manifest: Mapping[str, Any], record: Mapping[str, Any], manifest_text: str
) -> bool:
    """Whether a manifest's ``commits`` field cites at least one commit.

    The field is free text a worker wrote, and a run with nothing to commit
    writes a sentence that opens with the declaration word ``none`` — the shape
    a review delivers. Such a line is not a citation, so it must not answer the
    commit-for-changed-manifest guard's question: a manifest that names an
    in-repository path needs the commit that contains it, and a declared absence
    over one is a contradiction the guard must read as the missing commit it is.
    An entry that names a commit is a citation; a declared absence is not, and
    any other value counts as a citation, so an unrecognised spelling is refused
    rather than silently dropped. A commitless role's raw-field declaration is
    honoured first, so a sentence whose commas split it into several entries — or
    whose declaration word the list reader empties — is still read as the single
    absence it is rather than as a citation list.

    This is the one reader of the question: the write-time audit and the guard
    both ask it here, so the field cannot answer "cites" at the gate and "does
    not" at crew check --manifest. An entry of nothing but zeros is the count of
    commits written into a citation field, and the null object id it spells
    resolves to no commit in any store, so it cites nothing wherever this is
    asked. A value that reaches this reader structured rather than as a list
    carries no entry and cites nothing.
    """
    if _commits_field_declares_absence(manifest_text, record):
        return False
    commits = manifest.get("commits") or ()
    if not isinstance(commits, (list, tuple)):
        return False
    return any(
        entry
        and not _declares_absent_commits(entry)
        and not _ZERO_COUNT.fullmatch(entry)
        for entry in (str(item).strip() for item in commits)
    )


def _prose_changed_paths_name_no_paths(manifest: Mapping[str, Any]) -> bool:
    """True when the manifest's changed_paths declare none in prose.

    A report-only manifest states ``changed_paths: none under the repository;
    the sole deliverable is the report`` as free text, and the manifest parser
    keeps the whole sentence as the field's single item. Like the bare token
    ``none``, which the parser's none-values set already empties, prose that
    opens with the word ``none`` and continues declares no repository paths —
    so the commit-for-changed-manifest guard must not read a path out of it.
    Only the word ``none`` followed by more text counts: a real path that
    merely begins with those letters is untouched, and a list that still names
    a real path is not prose-none.
    """
    items = [str(item).strip() for item in (manifest.get("changed_paths") or ())]
    return bool(items) and all(
        bool(re.match(r"none(?:\s|$)", item, re.IGNORECASE)) for item in items
    )


def _changed_paths_declare_no_paths(
    manifest: Mapping[str, Any], record: Mapping[str, Any], manifest_text: str
) -> bool:
    """Whether a manifest's ``changed_paths`` field claims no repository paths.

    One rule, and it reads the claim rather than deciding the question. A field
    the reader finds empty claims nothing: no value at all, or the bare ``none``
    the parser's none-values set strips. A prose sentence that opens with the
    declaration word claims none for any role, which is the shape a report-only
    node writes. A commitless role's raw value is read beside the parsed list, on
    the same word boundary the ``commits`` field uses, so a value whose commas the
    list reader splits still declares what it opens with.

    This says only what the run says about itself. Whether the claim is true is
    not a matter of prose shape -- ``none.txt`` is a filename as plausibly as
    ``none`` is a declaration, and each narrower boundary tried here was answered
    by the next prose shape that spoofed it -- so for a commitless role it is
    settled from the worktree by ``_worktree_repository_changes`` before this is
    consulted.
    """
    if not manifest.get("changed_paths"):
        return True
    if _prose_changed_paths_name_no_paths(manifest):
        return True
    return _commitless_changed_paths_declares_absence(manifest_text, record)


def _changed_paths_inside_repository(
    manifest: Mapping[str, Any], record: Mapping[str, Any]
) -> tuple[str, ...]:
    """The manifest's changed paths that resolve under the run's own repository.

    A report-only run delivers its artefact outside every repository — a parsed
    review JSON under the crew reviews directory, a scratch file beside it — and
    its manifest names those paths while citing no commit, because there is
    nothing inside a repository to commit. So the commit-for-changed-manifest
    guard's real question is not whether ``changed_paths`` names anything, but
    whether any named path lies in *this run's* repository and so needs the
    commit that contains it. Asking the narrower question is what lets a
    finished run that has no commit to give be reconciled.

    An absolute path resolves as written. A relative path belongs to the
    repository unless a commitless run has that file inside its own durable run
    directory and neither repository nor worktree has a competing path. This
    reads run-local log names the same way as manifest log citations, without
    letting a missing file, an escaping symlink or a repository file stand in
    for an external deliverable. Without a repository root every item is kept.
    """
    items = [str(item).strip() for item in (manifest.get("changed_paths") or ())]
    root = str(record.get("repo") or record.get("worktree") or "").strip()
    if not root:
        return tuple(items)
    try:
        base = Path(root).expanduser().resolve()
    except (OSError, RuntimeError):
        return tuple(items)
    from reckon.crew.recovery import _pointer_role

    run_id = str(record.get("run_id") or "").strip()
    directory = (
        run_dir(run_id).resolve()
        if run_id and _pointer_role(record) in _COMMITLESS_ROLES
        else None
    )
    worktree = Path(str(record.get("worktree") or base)).expanduser()
    inside: list[str] = []
    for item in items:
        raw = Path(item).expanduser()
        if raw.is_absolute():
            try:
                resolved = raw.resolve()
            except (OSError, RuntimeError):
                resolved = raw
            try:
                resolved.relative_to(base)
            except ValueError:
                continue
            inside.append(item)
        elif ".." in raw.parts:
            continue
        else:
            if directory is not None:
                try:
                    artifact = (directory / raw).resolve()
                    if (
                        artifact.is_relative_to(directory)
                        and artifact.is_file()
                        and not (base / raw).exists()
                        and not (worktree / raw).exists()
                    ):
                        continue
                except (OSError, RuntimeError):
                    pass
            inside.append(item)
    return tuple(inside)


def _require_commit_for_changed_manifest(
    run_id: str, record: Mapping[str, Any], *, no_commit_reason: str = ""
) -> tuple[str, ...]:
    """Refuse a run whose claim and worktree disagree about a repository change.

    Two questions, one rule each. For a role that carries no repository work —
    review or investigate — the declaring field is not evidence, because no shape
    in a free-text field separates a filename from a declaration: ``none.txt`` is
    a path and ``none, no repository change`` opens with the declaration word, and
    a guard that reads the prose can be walked around by writing the next shape
    that looks like both. So a commitless role may promote with no commits only
    when its own worktree shows no repository change against the run's recorded
    base sha, measured by ``_worktree_repository_changes``; a worktree holding
    work and a manifest that cites no commit is refused, and the refusal names
    the paths git found. An unchanged worktree is therefore enough on its own:
    the manifest's ``changed_paths`` never requires a commit from a commitless
    role, because the plan a review names there was read rather than changed.
    Only a committing role reaches the second question below.

    A reason passed as ``no_commit_reason`` is the one thing that overrides the
    measurement: it is a coordinator's deliberate, auditable declaration that
    the worktree's changes are not being recorded as a commit, and the paths it
    covers are returned for the caller to record on the ledger beside the
    reason. No text a worker writes can do this — the manifest is never the
    authority — so a worktree read without that reason is refused.

    The second question belongs to the committing role: the manifest names a
    changed path that resolves under the run's own repository, so it needs the
    commit that contains it, and the field is empty or declares an absence. A run
    whose changed_paths lie entirely outside the repository — a report delivered
    to the crew reviews directory — promotes without a commit, which is its
    correct disposition, and a ``commits`` line that declares an absence is not a
    citation, so it does not answer the question either.
    """
    manifest_present, fresh = _manifest_freshness(record)
    if not manifest_present or not fresh:
        return ()
    try:
        manifest_text = Path(str(record["manifest_path"])).read_text(encoding="utf-8")
        manifest = parse_manifest(manifest_text)
    except (OSError, KeyError, ValueError):
        return ()
    if str(manifest.get("status") or "").strip().lower() != "complete":
        return ()
    cites_commit = _manifest_cites_a_commit(manifest, record, manifest_text)
    from reckon.crew.recovery import _pointer_role

    role = _pointer_role(record)
    if role in _COMMITLESS_ROLES and not cites_commit:
        changed = _worktree_repository_changes(record)
        if changed and str(no_commit_reason).strip():
            return changed
        if changed:
            raise CrewError(
                f"run {run_id!r} is a {role} run whose worktree has repository "
                "changes against its base, but its manifest cites no commit. "
                "Changed paths: " + ", ".join(changed) + ". A commitless role may "
                "promote with no commits only when its worktree shows no "
                "repository change: no commits beyond the base, no tracked "
                "modification, and no untracked repository file apart from the "
                "provisioned .venv symlink. Cite the commit that contains these "
                "paths, or pass --no-commit '<why>' to record deliberately that "
                "they are not being registered"
            )
        return ()
    if (
        _changed_paths_declare_no_paths(manifest, record, manifest_text)
        or cites_commit
        or not _changed_paths_inside_repository(manifest, record)
    ):
        return ()
    raise CrewError(
        f"run {run_id!r} has a complete manifest with changed_paths, but the "
        "manifest field 'commits' is missing. Promotion cannot verify changed "
        "repository paths without the commit that contains them"
    )


def _resolve_commits(*, cwd: Path, revisions: Iterable[str], run_id: str) -> list[str]:
    """Resolve every recorded revision to its canonical commit object id.

    An entry's ids are read as tokens: a revision followed by the subject it was
    committed under, and several revisions in one entry, both resolve to the
    commits they name, and the delivery check reads its citations the same way,
    so a manifest the check accepted is not refused here for spelling its
    citation as a log line. An entry whose leading revision admission reads by
    its own rule is read through that rule as a second attempt, so both
    spellings resolve.
    """
    from reckon.crew.queue_landing import _delivered_revision

    commits: list[str] = []
    for revision in revisions:
        resolved = _entry_commits(cwd, revision)
        if not resolved:
            candidate = _delivered_revision([revision]) or revision
            resolved = _entry_commits(cwd, str(candidate))
        if not resolved:
            # A commit that resolves somewhere else is not a bad sha, it is a
            # node whose write target was not its run repository — dispatched
            # without --repo and pointed at a foreign checkout by prose. Naming
            # the repository it does belong to turns a correct-but-opaque
            # refusal into the instruction for the next dispatch.
            elsewhere = _foreign_repository(revision, exclude=cwd)
            remedy = (
                f"it resolves in {elsewhere} instead, so that node belongs to "
                f"that repository: redispatch it with `--repo {elsewhere}` "
                "rather than granting a foreign checkout in its prose"
                if elsewhere is not None
                else "check that the worker committed rather than only staging, "
                "and that it committed in its own worktree"
            )
            raise CrewError(
                f"run {run_id!r} commit {revision!r} does not resolve to a "
                f"commit object in the run repository ({cwd}); {remedy}. "
                "Accepted forms: bare commit ids separated by spaces or commas, "
                "list or JSON-list entries containing an id optionally followed "
                "by its subject, or list entries written as 'commit: <id>'"
            )
        for commit in resolved:
            if commit not in commits:
                commits.append(commit)
    return commits


def _entry_commits(cwd: Path, entry: str, *, strict: bool = False) -> list[str]:
    """The commits one citation entry names, in the order it writes them.

    ``strict`` is the resolver's own keyword, passed through rather than
    restated: the caller choosing the revision the run's work reached reads an
    empty answer as licence to leave an entry out of the comparison, so it asks
    for a git that ran out of its bound or could not start to raise instead of
    arriving as a citation that names nothing.
    """
    found: list[str] = []
    for candidate in [entry, *_citation_tokens(str(entry))]:
        resolved = _resolve_commit(cwd, candidate, strict=strict)
        if resolved and resolved not in found:
            found.append(resolved)
    return found


def _promoted_revision(run_tree: Path, commit_list: Sequence[str]) -> str:
    """Resolve the revision a promotion asserts landed, or the empty string.

    The revision is the tip of the run's own work, so a later sweep can ask two
    questions of the branch it was promoted into: whether this commit is an
    ancestor of it, and whether a marker the change introduced survives there.
    A promotion also commits its own ledger row and plan comment into that
    branch, so recording the commit the promotion makes instead would make the
    ancestry question true by construction and unable to fail for any reason.

    The revision is the presented commit that descends from all the others, so
    the order a manifest lists its commits in never decides which revision the
    run's work reached. The cited commits are preferred over the worktree's
    ``HEAD`` because a shared checkout can advance under other runs between the
    commit and the promotion, and a cited commit is the revision whose diff
    promotion already measured.
    """
    if commit_list:
        return _descendant_commit(run_tree, commit_list)
    head = _commit_canonical_id(run_tree, "HEAD")
    return head or ""


def _descendant_commit(run_tree: Path, presented: Sequence[str]) -> str:
    """The presented commit that descends from all the presented commits.

    A run's manifest lists the commits it made in whatever order its worker
    wrote them, and a promotion that read a position out of that list promoted
    a revision the run never reached: the newest-first order prints the tip
    first, so the last position named the run's first commit and a promotion
    following the printed order was refused against a mis-selected revision.

    Each entry is resolved to the canonical object id its spelling names, so an
    abbreviation, a full sha and a branch name for one commit collapse to one
    candidate. Every entry must resolve: a citation that names no commit cannot
    be placed in the history, and leaving it out would let the remaining
    candidates agree on a tip the run never reached while this promotion
    recorded that tip as the revision the run's work ended at. So such a
    citation refuses the promotion, naming it and the tree it was read in, and
    never takes part in a comparison that would go on without it. The resolver
    runs strict, so a git that ran out of its bound or could not start raises as
    the instrument fault it is rather than reading as a citation that names
    nothing. The resolved candidates are then compared with git, and the one
    that every other candidate is an ancestor of is the run's tip. A set whose
    commits have no such single member is refused, naming every presented
    commit, because the revision the run's work reached cannot be told from the
    list and any pick would be a guess recorded as the promoted revision.
    """
    entries: list[str] = []
    seen: set[str] = set()
    for entry in presented:
        text = str(entry).strip()
        if not text:
            continue
        resolved = _entry_commits(run_tree, text, strict=True)
        if not resolved:
            raise CrewError(
                f"the citation {text!r} presented for this promotion names no "
                f"commit in the run's tree {run_tree}, so the revision the run's "
                "work reached cannot be chosen while it still has to be placed "
                "in the history. Present the commit the run's work ended at"
            )
        for canonical in resolved:
            if canonical in seen:
                continue
            seen.add(canonical)
            entries.append(canonical)
    if not entries:
        return ""
    descendants = [
        candidate
        for candidate in entries
        if all(
            other == candidate or _revision_is_ancestor(run_tree, other, candidate)
            for other in entries
        )
    ]
    if len(descendants) == 1:
        return descendants[0]
    listed = ", ".join(entries)
    raise CrewError(
        "the commits presented for this promotion have no single descendant: "
        f"{listed}; none of them descends from all the others, so the revision "
        "the run's work reached cannot be told from the list. Present the "
        "commit the run's work ended at"
    )


def _repository_relative_path(
    path: str, *, worktree: Path, repository: Path
) -> Path | None:
    """A path's repository-relative form when it resolves under the run's roots.

    One containment rule for every reader: a declaration is mapped onto a
    repository-relative root by the claim and the fence, and a changed path is
    asked the same question by promotion and the write-time audit, so the two
    surfaces cannot disagree about what lies inside the repository. An absolute
    path is the location itself and is inside when the recorded worktree or the
    repository contains it; a relative path is repository-relative unless it
    climbs out with ``..``. ``None`` means the path names no location inside.
    """
    raw = Path(str(path)).expanduser()
    if not raw.is_absolute():
        return None if ".." in raw.parts else raw
    for base in (worktree, repository):
        try:
            return raw.resolve().relative_to(base.resolve())
        except (OSError, RuntimeError, ValueError):
            continue
    return None


def _repository_scope_paths(
    declared_paths: Iterable[str], *, worktree: Path, repository: Path
) -> tuple[Path, ...]:
    """Map declared paths into repository-relative roots when possible."""
    roots: list[Path] = []
    for declared in declared_paths:
        relative = _repository_relative_path(
            str(declared), worktree=worktree, repository=repository
        )
        if relative is not None:
            roots.append(relative)
    return tuple(roots)


def _commit_parents(cwd: Path, revision: str) -> tuple[str, ...]:
    """Return the parents ``git`` reports for one revision, empty when unreadable.

    One read answers both questions the scope path and the citation guard ask of
    a revision — whether it is a merge at all, and whether it names a particular
    commit as a parent — so the invocation is owned here rather than repeated by
    each caller. A revision the tree cannot read has no parents to report, and
    the caller's question then answers itself as false.
    """
    parents = subprocess.run(
        ["git", "rev-list", "--parents", "-n1", revision],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if parents.returncode:
        return ()
    return tuple(parents.stdout.split()[1:])


def _merge_revisions(cwd: Path, revisions: Iterable[str]) -> list[str]:
    """Return the cited revisions that are merges rather than a worker's commit."""
    return [
        revision for revision in revisions if len(_commit_parents(cwd, revision)) > 1
    ]


def _scope_worktree(record: Mapping[str, Any], tree: Path) -> Path:
    """Return the worktree a declared write path resolves against.

    ``tree`` is the caller's readable tree, which falls back to the repository
    once the run's worktree directory has been reclaimed — correct for reading
    a tree, wrong for resolving a declaration. An absolute write path dispatch
    granted under that worktree still names a location inside the repository,
    and the write-time audit resolves it against the recorded worktree, which
    never falls back. Resolving against the repository instead loses the
    mapping, so the same declaration reads as stray at promotion and in scope
    at the write-time check. The recorded worktree is the authority here
    whether or not it still exists on disk.
    """
    return Path(str(record.get("worktree") or tree))


def _changed_artifacts_needing_acceptance(
    changed_paths: Iterable[str],
    *,
    record: Mapping[str, Any],
    tree: Path,
) -> tuple[str, ...]:
    """Return changed paths whose class a merge cannot reconcile.

    A declared write path is a hint rather than a boundary, so a run that
    delivers a source file beside the one it declared needs no acceptance: its
    worktree is its own and the merge reconciles the edit. What still needs one
    is the class git cannot merge — a plan document, generated state, a
    cumulative evidence record, a figure topic directory, a dependency lock or a
    binary receipt — because a second writer of one of those replaces the first
    with nothing left over: no commit to rebase, no conflict to resolve.

    The classes are read through the module that decides them for a claim and a
    fence, so the three surfaces cannot disagree about which paths still fence:
    a path outside the run's repository needs a declaration here for the same
    reason the write-time audit refuses it, rather than reading as a mergeable
    file and being accepted without one.
    """
    return tuple(
        str(path)
        for path in changed_paths
        if _declaration_needed_kind(str(path), record=record, tree=tree)
    )


def _exclusive_kind(path: str, *, record: Mapping[str, Any], tree: Path) -> str:
    """The kind of artifact that makes an undeclared path refuse, or ``""``.

    Read through the module that decides the same question for a claim and a
    fence, so promotion, the write-time audit and the dispatch fence cannot
    disagree about which paths still fence.
    """
    from reckon.crew.runs import EXCLUSIVE_PATH_KINDS, _shared_write_paths

    repository = Path(str(record.get("repo") or tree))
    shared = _shared_write_paths(str(record.get("project") or ""), repository)
    pattern = shared.exclusive_pattern(str(path))
    if not pattern:
        return ""
    return dict(EXCLUSIVE_PATH_KINDS).get(pattern, pattern)


def _declaration_needed_kind(
    path: str, *, record: Mapping[str, Any], tree: Path
) -> str:
    """Why one changed path needs a declaration of its own, or ``""`` when none.

    A run works in its own worktree, so the merge reconciles an edit to any file
    and a run may change anything in its repository without naming it. Two
    classes are exceptions, and both are properties of a path rather than of the
    dispatch that delivered it: the artifacts a project declares exclusive,
    because a second writer replaces the first with nothing left over, and a
    location outside the run's repository, because the landing cannot carry a
    path its own history does not contain.

    The returned string is the sentence a refusal adds after the path, so the
    reader learns what the path is rather than only which glob matched it.
    """
    kind = _exclusive_kind(path, record=record, tree=tree)
    if kind:
        return kind
    if (
        _repository_relative_path(
            path,
            worktree=_scope_worktree(record, tree),
            repository=Path(str(record.get("repo") or tree)),
        )
        is None
    ):
        return "a path outside the run's repository"
    return ""


def _declaration_needed_paths(
    changed_paths: Iterable[str],
    *,
    record: Mapping[str, Any],
    tree: Path,
) -> tuple[tuple[str, str], ...]:
    """The changed paths a landing cannot proceed without a declaration for.

    Each entry pairs the path with the kind a refusal names, so the write-time
    audit and promotion refuse the same set of paths for the same stated reason
    rather than each deciding it separately.
    """
    needed: list[tuple[str, str]] = []
    for path in changed_paths:
        text = str(path)
        kind = _declaration_needed_kind(text, record=record, tree=tree)
        if kind:
            needed.append((text, kind))
    return tuple(needed)


def _outside_declared_scope(
    changed_paths: Iterable[str],
    declared_paths: Iterable[str],
    *,
    record: Mapping[str, Any],
    tree: Path,
) -> tuple[str, ...]:
    """Return changed paths the run's declared write scope does not contain.

    One contract, one implementation: this delegates to the write-time audit's
    own test rather than repeating its containment rule, so a manifest a worker
    was told passes is a manifest promotion accepts. Delegating also carries two
    declarations the containment rule alone dropped. A declaration naming a
    location outside the repository resolves to no repository-relative root, and
    is compared as the absolute path it already is, so it still decides what it
    grants — a review's store record is the real case, since its deliverable is
    written beside the run it read rather than inside the repository. And the
    revision-keyed record written beside a declared store path is that same
    deliverable under another name.

    The worktree the declaration is resolved against is the run's recorded one,
    not the caller's readable tree: a reclaimed worktree leaves the record as
    the only place the resolution can be made, and resolving against the
    repository instead loses the mapping for an absolute grant made under it.
    """
    worktree = _scope_worktree(record, tree)
    repository = Path(str(record.get("repo") or tree))
    declarations = tuple(str(path) for path in declared_paths)
    return tuple(
        str(changed)
        for changed in changed_paths
        if not path_within_declared_scope(
            changed, declarations, worktree=worktree, repository=repository
        )
    )


def _path_change_reaches_integration_head(
    repository: Path,
    commits: Sequence[str],
    path: str,
) -> bool:
    """Report whether the run's change to ``path`` is behind the integration head.

    The integration head is the repository's own HEAD — the branch the landing
    checkout carries, the same reading recovery uses when it asks whether a
    run's commits are on the primary branch. The run's change to the path is
    read from each cited commit's own diff against its first parent, the
    instrument ``_committed_scope`` charges the run by, so a cited merge counts
    the content it brought rather than what it resolved to. Every cited commit
    that changed the path must be strictly behind the head: a cited commit that
    is the head itself was integrated by no later commit, so the tip a live
    peer's claim races is the run's own, and the claim still refuses. A path no
    cited commit changed admits nothing here, because the run's change to it
    cannot be read from the citations the promotion presents.
    """
    touched = False
    for commit in commits:
        changed = subprocess.run(
            [
                "git",
                "diff",
                "--name-only",
                "--no-renames",
                f"{commit}^1",
                commit,
                "--",
                path,
            ],
            cwd=repository,
            capture_output=True,
            text=True,
            check=False,
        )
        if changed.returncode:
            raise CrewError(
                f"git could not read the change {commit} made to {path} in "
                f"{repository}: "
                f"{changed.stderr.strip() or changed.stdout.strip() or changed.returncode}"
            )
        if not changed.stdout.strip():
            continue
        touched = True
        if not _revision_is_ancestor(repository, commit, "HEAD"):
            return False
        if _revision_is_ancestor(repository, "HEAD", commit):
            return False
    return touched


def _outside_scope_paths_and_kinds(
    outside: Iterable[str | tuple[str, str]],
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Split the paths needing a declaration from the kind each refusal names.

    The write-time audit hands promotion ``(path, kind)`` pairs, so a promotion
    refusal states the same kind the audit does. A caller that only names paths
    still works: its paths carry no kind and are named alone. Later entries win,
    so one path presented twice is named with the kind most recently stated.
    """
    paths: list[str] = []
    kinds: dict[str, str] = {}
    for entry in outside:
        if isinstance(entry, tuple):
            path, kind = str(entry[0]), str(entry[1])
        else:
            path = str(entry)
        paths.append(path)
        if isinstance(entry, tuple) and kind:
            kinds[path] = kind
    return tuple(paths), kinds


def _named_with_kinds(paths: Iterable[str], kinds: Mapping[str, str]) -> str:
    """Name each path beside its kind, where a kind is known."""
    return ", ".join(
        f"{path} ({kinds[path]})" if kinds.get(path) else path for path in paths
    )


def _accepted_scope_exceptions(
    run_id: str,
    outside: Iterable[str | tuple[str, str]],
    accepted_paths: Mapping[str, str] | None,
    *,
    record: Mapping[str, Any],
    tree: Path,
    commits: Sequence[str],
) -> list[dict[str, Any]]:
    """Validate deliberate companion paths and return their durable account.

    A live run's claim refuses an acceptance only while it protects something.
    A path whose change by this run is already behind the integration head is
    admitted despite the claim, because what the refusal blocks there is the
    ledger record of a landing that has happened, not a concurrent edit. A
    claim held by a peer whose process has ended and whose manifest is terminal
    is admitted too: that peer is editing nothing, its worktree is fixed, and
    whichever run lands second merges on top. A claim held by a request that
    has never launched — queued, upstream-waiting or held — is admitted by
    ``claim_disposition``, which judges it by its phase: with no worker and no
    worktree it edits nothing, so its claim protects nothing until it launches.
    Every admission is written on the acceptance, and the peer's claim and
    pointer are left untouched.

    ``outside`` is the set whose acceptance the landing cannot proceed without.
    Each entry may name just the path or pair it with the kind the audit would
    name, so a refusal states what the path is rather than only where it is.
    A companion source file needs no acceptance at all, so it never reaches here.
    """
    from reckon.crew.dispatch_claims import stopped_with_terminal_manifest

    outside_paths, kinds = _outside_scope_paths_and_kinds(outside)
    supplied = accepted_paths or {}
    if not supplied:
        raise CrewError(
            f"run {run_id!r} changed paths outside its declared "
            f"write scope: {_named_with_kinds(outside_paths, kinds)}"
        )
    if not isinstance(supplied, Mapping):
        raise CrewError("accepted paths must map each repository path to its reason")

    repository = Path(str(record.get("repo") or tree)).resolve()
    normalized: dict[str, str] = {}
    for raw_path, raw_reason in supplied.items():
        roots = _repository_scope_paths(
            (str(raw_path),),
            worktree=_scope_worktree(record, tree),
            repository=repository,
        )
        if len(roots) != 1:
            raise CrewError(
                f"accepted path {raw_path!r} is not inside the run repository"
            )
        path = roots[0].as_posix()
        reason = str(raw_reason).strip()
        if not reason:
            raise CrewError(f"accepted path {path!r} requires a stated reason")
        if path in normalized:
            raise CrewError(f"accepted path {path!r} was named more than once")
        normalized[path] = reason

    outside_set = set(outside_paths)
    unaccepted = sorted(outside_set - normalized.keys())
    if unaccepted:
        raise CrewError(
            f"run {run_id!r} changed paths outside its declared "
            f"write scope: {_named_with_kinds(unaccepted, kinds)}"
        )

    shared_files = _shared_write_paths(str(record.get("project") or ""), repository)
    integrated_claims: dict[str, list[dict[str, str]]] = {}
    stopped_claims: dict[str, list[dict[str, str]]] = {}
    parked_claims: dict[str, list[dict[str, str]]] = {}
    stopped_peers: dict[str, bool] = {}
    path_integrated: dict[str, bool] = {}
    for pointer in list_live():
        peer_run = str(pointer.get("run_id") or "")
        if not peer_run or peer_run == run_id:
            continue
        peer_repository = Path(str(pointer.get("repo") or ".")).resolve()
        if peer_repository != repository:
            continue
        peer_node = pointer.get("node")
        if not isinstance(peer_node, Mapping):
            continue
        peer_tree = Path(str(pointer.get("worktree") or peer_repository))
        claims = _repository_scope_paths(
            peer_node.get("write_paths") or (),
            worktree=peer_tree,
            repository=peer_repository,
        )
        for path in sorted(normalized):
            candidate = Path(path)
            for claim in claims:
                if (
                    candidate == claim
                    or candidate.is_relative_to(claim)
                    or claim.is_relative_to(candidate)
                ):
                    # Scope grants on source paths do not reserve them against
                    # peers; isolated edits are reconciled by the merge.
                    if _claim_paths_share(shared_files, path, claim.as_posix()):
                        continue
                    if str(pointer.get("phase") or "") in WAITING_REQUEST_PHASES:
                        # A queued, upstream-waiting or held request has no
                        # worker and no worktree, so it edits nothing and its
                        # claim protects nothing. It is judged by the same rule
                        # every other claim walk uses, and its pointer is left
                        # untouched: the claim still fences the path when the
                        # request reaches launch.
                        disposition = claim_disposition(pointer)
                        if not disposition.binding:
                            parked_claims.setdefault(path, []).append(
                                {
                                    "run_id": peer_run,
                                    "claim": claim.as_posix(),
                                    "phase": str(pointer.get("phase") or ""),
                                }
                            )
                            continue
                    if peer_run not in stopped_peers:
                        stopped_peers[peer_run] = stopped_with_terminal_manifest(
                            pointer
                        )
                    if stopped_peers[peer_run]:
                        # A stopped peer with a terminal manifest edits nothing,
                        # so its claim protects nothing: the acceptance is
                        # admitted and the claim is named on it, exactly as an
                        # already-integrated claim is.
                        stopped_claims.setdefault(path, []).append(
                            {"run_id": peer_run, "claim": claim.as_posix()}
                        )
                        continue
                    if path not in path_integrated:
                        path_integrated[path] = _path_change_reaches_integration_head(
                            repository, commits, path
                        )
                    if path_integrated[path]:
                        # The refusal this claim would raise protects two runs
                        # from editing one file concurrently; a change already
                        # behind the integration head is not at risk from the
                        # peer's live edit, so the claim is noted on the
                        # acceptance and left untouched.
                        integrated_claims.setdefault(path, []).append(
                            {"run_id": peer_run, "claim": claim.as_posix()}
                        )
                        continue
                    exclusive = _exclusive_write_pattern(shared_files, path)
                    pattern_reason = (
                        f"; exclusive pattern {exclusive!r}" if exclusive else ""
                    )
                    raise CrewError(
                        f"run {run_id!r} cannot accept {path}: live run "
                        f"{peer_run!r} claims {claim.as_posix()}{pattern_reason}"
                    )

    accepted: list[dict[str, Any]] = []
    for path in sorted(normalized):
        entry: dict[str, Any] = {"path": path, "reason": normalized[path]}
        if path in integrated_claims:
            peers = sorted(
                {(claim["run_id"], claim["claim"]) for claim in integrated_claims[path]}
            )
            entry["already_integrated"] = True
            entry["peer_claims"] = [
                {"run_id": peer_run, "claim": claim} for peer_run, claim in peers
            ]
        if path in stopped_claims:
            stopped = sorted(
                {(row["run_id"], row["claim"]) for row in stopped_claims[path]}
            )
            entry["stopped_peer_claims"] = [
                {"run_id": peer_run, "claim": claim} for peer_run, claim in stopped
            ]
        if path in parked_claims:
            parked = sorted(
                {
                    (row["run_id"], row["claim"], row["phase"])
                    for row in parked_claims[path]
                }
            )
            entry["waiting_request_claims"] = [
                {"run_id": peer_run, "claim": claim, "phase": phase}
                for peer_run, claim, phase in parked
            ]
        accepted.append(entry)
    return accepted


def _snapshot_entries(tree: Mapping[str, Any]) -> set[tuple[str, str]]:
    entries = tree.get("status_entries") or ()
    return {
        (str(entry.get("code") or ""), str(entry.get("path") or ""))
        for entry in entries
        if isinstance(entry, Mapping) and str(entry.get("path") or "")
    }


def _run_directory_tree_snapshot(run_id: str) -> Mapping[str, Any] | None:
    """Read the boundary snapshot a per-run supervisor left in the run directory.

    The snapshot is taken by the supervisor after dispatch's writes and before
    the worker's spawn, and its cost grows with the repository's worktree count,
    so it is written to the run directory rather than carried on the pointer
    dispatch returns. A run dispatched before the supervisor existed keeps its
    snapshot on the pointer, which the caller falls back to.
    """
    try:
        data = json.loads((run_dir(run_id) / "tree-snapshot.json").read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, Mapping) else None


def _repository_tree_boundary_violations(
    run_id: str, record: Mapping[str, Any]
) -> list[str]:
    """Return the stray uncommitted edits found in another dispatch-visible tree.

    A declared path on the project's shared-write list is not one of them: the
    list is resolved through the same helper the accepted-path check reads, and
    dispatch admits a concurrent claim there, so a peer's in-flight edit says
    nothing about this run's boundary. A dirty path in a live peer's worktree is
    not one either where that peer's own declaration covers it: it is the peer's
    in-flight work, charged at the peer's own completion, so a shared directory
    grant does not make each holder refuse the other's file. A path the peer does
    not declare is a stray edit this check exists to catch, so it stays charged
    here even inside a live peer's worktree.
    """
    snapshot = _run_directory_tree_snapshot(run_id)
    if snapshot is None:
        snapshot = record.get("repository_tree_snapshot")
    if not isinstance(snapshot, Mapping):
        return []
    before_trees = snapshot.get("trees")
    if not isinstance(before_trees, list):
        return []
    repository = Path(str(record.get("repo") or ".")).resolve()
    # The own tree is the worktree only: the repository is not a fallback here,
    # because the main checkout is a tree this run did not work in and
    # excluding it would drop the very edits this scan exists to report. A
    # blank field names no tree rather than the current directory.
    own_tree = _record_worktree(record)
    worktree_field = str(record.get("worktree") or "").strip()
    # A fenced run's boundary check reads only its own worktree and the main
    # checkout: every other tree is a write the operating system already
    # refused. The recorded fact is read rather than the current default, so a
    # later change to the default cannot redefine what a run already dispatched
    # is checked against. A record written before the field existed carries
    # neither value and keeps the full scan.
    if record.get("fenced") is True and worktree_field:
        roots: list[str | Path] | None = _boundary_tree_roots(
            repository, worktree_field
        )
    else:
        roots = [
            str(tree.get("path") or "")
            for tree in before_trees
            if isinstance(tree, Mapping) and str(tree.get("path") or "")
        ]
    declared = (record.get("node") or {}).get("write_paths") or ()
    if own_tree is not None:
        from reckon.crew.promotion_evidence import _merge_repair_scope

        head = _resolve_commit(own_tree, "HEAD", strict=True)
        repaired_scope = (
            _merge_repair_scope(record, tree=own_tree, head=head) if head else None
        )
        if repaired_scope is not None:
            outside = _outside_declared_scope(
                repaired_scope.paths, declared, record=record, tree=own_tree
            )
            declared = tuple(
                path for path in repaired_scope.paths if path not in outside
            )
    declared_roots = _repository_scope_paths(
        declared,
        worktree=own_tree if own_tree is not None else repository,
        repository=repository,
    )
    # The scan charges a changed path only when the run declares it, so the
    # untracked read is bounded to those roots: an untracked directory outside
    # every one of them holds nothing this check can refuse, and walking it once
    # per file is what a shared checkout's worktree, cache and tool trees cost.
    current = _repository_tree_snapshot(
        repository, roots=roots, untracked_roots=declared_roots
    )
    after_by_path = {
        str(tree.get("path") or ""): tree
        for tree in current["trees"]
        if isinstance(tree, Mapping)
    }
    shared_files = _shared_write_paths(str(record.get("project") or ""), repository)
    # The paths each live peer holds its worktree for, resolved through the same
    # helper this run's own declaration reads. A dirty path in a peer's worktree
    # is that peer's own work only where the peer's declaration covers it; a path
    # the peer does not declare is a stray edit this check exists to catch.
    # Every tree a live pointer names, whatever phase it carries: a run parked
    # on an external wait keeps its pointer while its worker is between turns,
    # so a tree it names is not free for this run to charge.
    held_trees = {tree for tree in _live_pointer_worktrees() if tree != own_tree}
    peer_grants: dict[Path, list[Path]] = {}
    # A pointer naming no worktree names no tree: a blank field resolved as
    # Path("") is the directory this promotion started in, and a live claim on
    # that tree would read this pointer's declaration onto it.
    for pointer in list_live():
        peer_tree = _record_worktree(pointer)
        if peer_tree is None or peer_tree not in held_trees:
            continue
        if Path(str(pointer.get("repo") or ".")).resolve() != repository:
            continue
        peer_node = pointer.get("node")
        if not isinstance(peer_node, Mapping):
            continue
        peer_grants.setdefault(peer_tree, []).extend(
            _repository_scope_paths(
                peer_node.get("write_paths") or (),
                worktree=peer_tree,
                repository=repository,
            )
        )
    terminal_shadows = _shadow_worktree_records(
        repository, str(record.get("project") or "") or None
    )
    violations: list[str] = []
    for before in before_trees:
        if not isinstance(before, Mapping):
            continue
        raw_path = str(before.get("path") or "")
        if not raw_path:
            continue
        path = Path(raw_path).resolve()
        if own_tree is not None and path == own_tree:
            continue
        peer_roots = peer_grants.get(path, ())
        shadow_record = terminal_shadows.get(path)
        if (
            shadow_record is not None
            and _is_shadow(shadow_record)
            and _shadow_patch_retained(shadow_record)
        ):
            # Committed shadow records are terminal, and their retained patch
            # is the durable form of the worktree changes. The worktree may
            # therefore keep that evidence without impersonating a live peer
            # edit at the same declared path.
            continue
        after = after_by_path.get(str(path))
        if after is None or not after.get("available", False):
            continue
        status_changed = str(before.get("status_digest") or "") != str(
            after.get("status_digest") or ""
        )
        if not status_changed:
            continue
        # An uncommitted edit on a declared path the project publishes as
        # shareable admits a concurrent editor, so it says nothing about this
        # run's boundary; only a declared path off that list can violate it.
        # The membership test is the declaration's own: a claim on a source path
        # shares by default, and reading that default here would exempt every
        # path a merge can reconcile and leave this guard with nothing to
        # refuse — which is how a stray source edit went unreported, since every
        # source and test path shares. A path a live peer holds under its own
        # declaration is the peer's work, not this run's, so it is exempt too; a
        # path the peer does not declare stays charged here.
        changed_paths = {
            changed
            for _, changed in _snapshot_entries(after) - _snapshot_entries(before)
            if changed not in shared_files
            and any(
                Path(changed) == root or Path(changed).is_relative_to(root)
                for root in declared_roots
            )
            and not any(
                Path(changed) == root or Path(changed).is_relative_to(root)
                for root in peer_roots
            )
        }
        label = "main checkout" if path == repository else "peer worktree"
        if changed_paths:
            violations.extend(
                f"{changed} in {label} {path}" for changed in sorted(changed_paths)
            )
    return violations


BOUNDARY_REFERENT_MAX_AGE_SECONDS = 7 * 24 * 3600


def _boundary_has_no_referent(record: Mapping[str, Any]) -> str:
    """State why a boundary check has no worktree to attribute changes to.

    Two states make the walk meaningless, and each is reported in the terms a
    reader can act on. A record whose worktree is gone has nothing to compare
    against: the walk then measures today's trees against a baseline from
    dispatch, so every edit made since reads as this run's. A surviving
    worktree whose dispatch predates the stated bound has the same defect, since
    a week of everyone's work sits between its baseline and now. Returns an
    empty string when a referent survives, which keeps the ordinary per-path
    check in force.
    """
    worktree = str(record.get("worktree") or "").strip()
    if not worktree:
        return "its record names no worktree to check against"
    if not Path(worktree).is_dir():
        return f"its worktree {worktree} is gone"
    age = _elapsed_seconds(record.get("created_at"), _utc_now())
    if age is not None and age > BOUNDARY_REFERENT_MAX_AGE_SECONDS:
        days = BOUNDARY_REFERENT_MAX_AGE_SECONDS // 86400
        return f"its base is older than the {days}-day bound this check can attribute"
    return ""


def _require_repository_tree_boundary(
    run_id: str, record: Mapping[str, Any], *, waiver_reason: str = ""
) -> dict[str, Any] | None:
    """Refuse a stray uncommitted edit in another dispatch-visible tree.

    A genuine violation may be waived with a required reason, which is
    recorded on the promoted run rather than erased. A waiver offered against
    a run with nothing to waive is itself refused, naming that nothing was
    waived — an unconditional waiver would stop meaning anything.
    """
    reason = str(waiver_reason).strip()
    violations = _repository_tree_boundary_violations(run_id, record)
    if violations:
        # A run whose own worktree no longer survives cannot be attributed the
        # changes the walk finds: with the tree gone and its base older than the
        # diff it would be measured against, every edit another run made since
        # reads as this run's. Enumerating them asks the operator for one false
        # claim per path; the honest report is that the check has no referent,
        # resolved by a single acknowledgement.
        no_referent = _boundary_has_no_referent(record)
        if no_referent:
            if not reason:
                raise CrewError(
                    f"run {run_id!r} cannot have its repository-tree boundary "
                    f"checked: {no_referent}. The changes the walk found "
                    f"({', '.join(violations)}) cannot be attributed to this run. "
                    "A run whose worktree survives is checked per path; this one "
                    "takes a single acknowledgement — pass "
                    "--waive-boundary-refusal REASON to record that you accept "
                    "the boundary could not be checked"
                )
            return {
                "reason": reason,
                "no_referent": no_referent,
                "waived_paths": list(violations),
            }
        if not reason:
            raise CrewError(
                f"run {run_id!r} has uncommitted changes at its declared paths "
                f"outside its own worktree: {', '.join(violations)}"
            )
        return {"reason": reason, "waived_paths": list(violations)}
    if reason:
        raise CrewError(
            f"run {run_id!r} has no repository-tree boundary violation for "
            f"--waive-boundary-refusal {reason!r} to waive"
        )
    return None


def _is_shadow(record: Mapping[str, Any]) -> bool:
    """Return whether a live or committed record is shadow evidence."""
    lineage = record.get("lineage")
    return isinstance(lineage, Mapping) and lineage.get("kind") == "shadow"


def _write_shadow_patch(record: Mapping[str, Any]) -> Path:
    """Persist the complete diff from a shadow's fixed base, including new files."""
    run_id = str(record.get("run_id") or "")
    worktree = _record_worktree(record)
    base = str(record.get("base_sha") or "")
    if worktree is None:
        raise CrewError(
            f"shadow run {run_id!r} has no readable worktree; its patch cannot be preserved"
        )
    if not _resolve_commit(worktree, base):
        raise CrewError(
            f"shadow run {run_id!r} base {base!r} is not reachable in its worktree"
        )

    tracked = subprocess.run(
        ["git", "diff", "--binary", "--no-ext-diff", base, "--"],
        cwd=worktree,
        capture_output=True,
        check=False,
    )
    if tracked.returncode:
        raise CrewError(f"shadow run {run_id!r} could not produce its tracked diff")
    patch = bytearray(tracked.stdout)

    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=worktree,
        capture_output=True,
        check=False,
    )
    if untracked.returncode:
        raise CrewError(f"shadow run {run_id!r} could not enumerate new files")
    for raw_path in (item for item in untracked.stdout.split(b"\0") if item):
        path = os.fsdecode(raw_path)
        addition = subprocess.run(
            ["git", "diff", "--no-index", "--binary", "--", "/dev/null", path],
            cwd=worktree,
            capture_output=True,
            check=False,
        )
        if addition.returncode not in (0, 1):
            raise CrewError(
                f"shadow run {run_id!r} could not preserve new file {path!r}"
            )
        if patch and not patch.endswith(b"\n"):
            patch.extend(b"\n")
        patch.extend(addition.stdout)

    artifact = run_dir(run_id) / "shadow.patch"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_bytes(bytes(patch))
    return artifact


def _shadow_patch_stat(path: Path, *, cwd: Path) -> dict[str, int]:
    """Derive line and file counts from the retained patch artifact."""
    if not path.read_bytes():
        return {"added": 0, "removed": 0, "files": 0}
    result = subprocess.run(
        ["git", "apply", "--numstat", str(path)],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise CrewError(f"shadow patch {path} is not a measurable git patch")
    added = removed = files = 0
    for line in result.stdout.splitlines():
        fields = line.split("\t", 2)
        if len(fields) != 3:
            continue
        files += 1
        added += int(fields[0]) if fields[0].isdigit() else 0
        removed += int(fields[1]) if fields[1].isdigit() else 0
    return {"added": added, "removed": removed, "files": files}


def _elapsed_seconds(start: Any, end: Any) -> int | None:
    """Return whole seconds between two ISO-8601 stamps, or None."""
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    first = parse_utc(start)
    last = parse_utc(end)
    if first is None or last is None:
        return None
    return max(0, int((last - first).total_seconds()))


def _assume_utc_if_naive(value: str) -> str:
    """Attach UTC to a completion stamp that carries no timezone."""
    parsed = parse_iso(value)
    if parsed is None or parsed.tzinfo is not None:
        return value
    return parsed.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")


def _wall_exceeded_budget(wall_seconds: int | None, time_budget: Any) -> bool:
    """Flag wall time beyond the bounded multiple used to identify stalls."""
    if wall_seconds is None:
        return False
    try:
        budget_seconds = parse_duration(str(time_budget))
    except CrewError:
        return False
    return wall_seconds > STALL_BUDGET_MULTIPLE * budget_seconds


def _run_streams(path: Path) -> list[Path]:
    """Return the original stream followed by resumes and lane changes."""
    from reckon.crew import metering

    return metering.run_streams(path)


def _record_stream_paths(record: Mapping[str, Any]) -> list[Path]:
    """Every surviving stream path a run's tool calls appear in.

    ``log_path`` is the stream file the launcher wrote and resumes live beside
    it; the run directory is the fallback when a pointer never carried one, so
    a record whose launcher recorded nothing still reaches whatever stream
    survived.
    """
    candidates: list[Path] = []
    gathered: set[Path] = set()
    for candidate in _run_streams(Path(str(record.get("log_path") or ""))):
        if candidate not in gathered:
            candidates.append(candidate)
            gathered.add(candidate)
    run_stream = run_dir(str(record.get("run_id") or "")) / "stream.jsonl"
    for candidate in _run_streams(run_stream):
        if candidate not in gathered:
            candidates.append(candidate)
            gathered.add(candidate)
    return candidates


def _primary_read_targets(
    primary: Mapping[str, Any], tree: Path | None
) -> tuple[str, tuple[str, ...]]:
    """The landed commit and changed paths a shadow could have read.

    The commit is the primary row's own cited sha, resolved at its promotion,
    and the paths are the files that sha changed, read back from the shared
    object store so no manifest or fixture needs to have named them. A primary
    with no cited commit (a shadow of a shadow, which does not land code) has
    nothing a run could read as an answer, and a run whose record names no
    readable tree has nowhere to read the paths back from: both answer with no
    targets rather than consulting a tree the run was never dispatched for.
    """
    commits = [str(sha) for sha in (primary.get("commits") or ()) if str(sha).strip()]
    commit = commits[-1] if commits else ""
    if not commit or tree is None:
        return "", ()
    canonical = _resolve_commit(tree, commit)
    if not canonical:
        return commit, ()
    result = subprocess.run(
        [
            "git",
            "diff-tree",
            "--root",
            "--no-commit-id",
            "--name-only",
            "-r",
            canonical,
        ],
        cwd=str(tree),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        return commit, ()
    return commit, tuple(line for line in result.stdout.splitlines() if line.strip())


def _primary_read_surfaces(
    primary: Mapping[str, Any], project: str
) -> tuple[str, tuple[str, ...], str]:
    """The primary's run directory, review records and worktree, when known.

    The primary's committed *files* are one channel to its answer; its own
    records are another, and they hold its reasoning and its numbers rather
    than its landed code. Three surfaces carry them: the run directory under
    the crew runs root, the review record files stored for the run, and the
    worktree its row names. A surface that cannot be resolved answers empty and
    is simply not looked for — a shadow cannot read a record that is not there.

    This and :func:`_primary_read_targets` are the one place a primary's
    readable paths are resolved; the contamination scan and the launch fence
    both read them from here so the two cannot drift.
    """
    run_id = str(primary.get("run_id") or "")
    run_directory = str(run_dir(run_id)) if run_id else ""
    review_records = _primary_review_record_paths(primary, project)
    retention = primary.get("worktree_retention")
    worktree = ""
    if isinstance(retention, Mapping):
        worktree = str(retention.get("worktree") or "").strip()
    return run_directory, review_records, worktree


def _allocated_read_surfaces(
    *, run_id: str, worktree: str, project: str
) -> tuple[str, ...]:
    """The readable surfaces an allocated-but-unlaunched arm already names.

    A paired dispatch fixes both arms' run ids and worktree paths before either
    launches, so each arm's fence is composed from the partner's allocation
    rather than from a pointer or a ledger row the partner does not have yet.
    The surfaces the allocation names are resolved through
    :func:`_primary_read_surfaces`, the same function the contamination scan
    reads them from, so the launch fence and the scan cannot disagree about what
    an arm could have read. A review record is looked for the same way it is for
    a promoted primary and answers empty until one is stored; a not-yet-created
    run directory is still a path worth masking, because the partner's own
    worker will write its stream and records there.
    """
    allocation: dict[str, Any] = {
        "run_id": str(run_id),
        "worktree_retention": {"worktree": str(worktree)},
    }
    run_directory, review_records, resolved_worktree = _primary_read_surfaces(
        allocation, project
    )
    return tuple(
        path for path in (run_directory, resolved_worktree, *review_records) if path
    )


def _primary_review_record_paths(
    primary: Mapping[str, Any], project: str
) -> tuple[str, ...]:
    """The review record files stored for the primary run, when any exist.

    A review's staging path is ``<store>/<project>/<run-id>.json`` with an
    ``.at-<sha>`` sibling per reviewed head, so both are named. The siblings are
    resolved on their own: the staging file is absent once a later round or a
    promotion has moved past it, and the per-head records behind it still hold an
    answer a shadow could have read. Only files present on disk are returned: a
    path that does not exist holds nothing to read, and no mask worth composing.
    """
    run_id = str(primary.get("run_id") or "")
    if not run_id or not project:
        return ()
    base = review_path(project, run_id)
    records: list[str] = []
    if base.is_file():
        records.append(str(base))
    records.extend(
        str(path) for path in sorted(base.parent.glob(f"{run_id}.at-*.json"))
    )
    return tuple(records)


def _shadow_stream_contamination(
    record: Mapping[str, Any],
    ledger_runs: Iterable[Mapping[str, Any]],
    tree: Path | None,
) -> str | None:
    """Scan a shadow's streams for reads of its primary's landed answer.

    Detection runs at promotion, where both halves are already in hand: the
    primary's row in the ledger this promotion loaded and the run's own stream.
    A run that cannot see the run's row — its primary absent, or its stream
    gone — answers clean rather than refusing, because an instrument that fails
    must not become a refusal of its own. The scan runs even when the primary
    cites no commit, because a primary that landed nothing still has a run
    directory and review records a shadow can read.
    """
    lineage = record.get("lineage")
    primary_run_id = str((lineage or {}).get("primary_run_id") or "")
    if not primary_run_id:
        return None
    primary = next(
        (row for row in ledger_runs if str(row.get("run_id")) == primary_run_id),
        None,
    )
    if primary is None:
        return None
    commit, paths = _primary_read_targets(primary, tree)
    run_directory, review_records, primary_worktree = _primary_read_surfaces(
        primary, str(record.get("project") or "")
    )
    stream_paths = _record_stream_paths(record)
    if not stream_paths:
        return None
    calls = shadow_reads.stream_tool_calls(stream_paths)
    return shadow_reads.shadow_primary_read(
        calls,
        primary_commit=commit,
        primary_paths=paths,
        repo_root=str(record.get("repo") or ""),
        worktree=str(record.get("worktree") or ""),
        primary_run_dir=run_directory,
        primary_review_paths=review_records,
        primary_worktree=primary_worktree,
    )


def _declared_manifest_commits(record: Mapping[str, Any]) -> list[str]:
    """Commits a run's durable manifest declares, for landing-record detection.

    A commitless role writes what it did into the ``commits`` line as prose —
    ``none — this node writes a review record outside the repository`` — and
    the parsed field keeps that sentence where a citation list would be. Every
    caller resolves what this reader returns against the run's repository, so
    the sentence arrived as a citation naming no object: a read-only run was
    refused as an unresolvable commit, and ``--no-commit`` did not reach that
    check because it is about scope rather than about the ledger's commit list.
    The declaration parser is the one authority on whether the field declares
    an absence, and it is asked here, so one reader decides what the line says
    for the landing record, the figure twin check and the boundary check alike.
    A role that commits keeps the entry-by-entry reading, which is why the
    per-entry declaration is asked as well: ``commits: none (repository worktree
    remained clean)`` is the record stating it has no commit, and it reached the
    figure twin check as a citation naming no object — refused by its own
    declaration, which is the one value in this field no store can be asked
    about. An entry that opens with an absence word and continues with a
    revision (``none 7892cb69``) is not that declaration, so it stays here and
    is still refused by value.
    """
    manifest_path = str(record.get("manifest_path") or "")
    if not manifest_path:
        return []
    try:
        text = Path(manifest_path).read_text(encoding="utf-8")
        declared = parse_manifest(text)
    except (OSError, KeyError, ValueError):
        return []
    if _commits_field_declares_absence(text, record):
        return []
    return [
        str(sha).strip()
        for sha in (declared.get("commits") or [])
        if str(sha).strip() and not _declares_absent_commits(str(sha))
    ]


def _declared_manifest_landing(record: Mapping[str, Any]) -> str:
    """The ``landing:`` line a run's durable manifest declares, if any.

    A run records its landing in this line rather than editing the plan, so
    promotion can land it through the plan's own versioned write instead of
    depending on a merge of the plan HTML. A manifest that cannot be read
    yields no landing line, which keeps every other run on the existing path.
    """
    manifest_path = str(record.get("manifest_path") or "")
    if not manifest_path:
        return ""
    try:
        declared = parse_manifest(Path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, KeyError, ValueError):
        return ""
    return str(declared.get("landing") or "").strip()


def _worker_authored_landing_record(
    *,
    tree: Path,
    commits: Iterable[str],
    project: str,
    plan: str,
    comment_id: str,
) -> bool:
    """True when the run's own committed plan already carries the comment id.

    A worker that followed the landing contract wrote its record under this
    same run-derived comment id into its own tree, and the merge that later
    brings that record in resolves in the worker's favour. Reading the plan at
    the run's submitted commit detects the record before the merge, so
    promotion leaves the plan file untouched here and the merge cannot collide
    on a duplicate comment id.
    """
    revisions = [str(sha).strip() for sha in commits if str(sha).strip()]
    if not revisions:
        return False
    plan_file = _store._resolve_html_file(
        project, plan, root=tree, artifact_type="plan"
    )
    if plan_file is None:
        return False
    try:
        relative = plan_file.resolve().relative_to(tree.resolve())
    except ValueError:
        return False
    shown = _git(
        tree, "show", f"{revisions[-1]}:{'/'.join(relative.parts)}", check=False
    )
    return shown.returncode == 0 and f'data-id="{comment_id}"' in shown.stdout


def _section_identity(value: object) -> str:
    """The one identity every spelling of a plan section resolves to."""
    return section_record_id(str(value or "").strip())


def _landing_own_node_id(
    *, project: str, plan: str, section: str, run_id: str
) -> str | None:
    """The dispatch node id this run serves in its section, or ``None``.

    The run's own pointer is what proves it is one of the section's nodes at
    all: a run whose pointer is already gone names no node here, so a
    re-promotion cannot re-declare a section a coordinator has since reopened.
    The returned id is what ``nodes_awaiting_landing`` takes as ``node_id``, so
    a pointer serving this same dispatch node is not read as a second node.
    """
    if not (project and plan and section and run_id):
        return None
    wanted = _section_identity(section)
    try:
        pointers = list_live(project=project)
    except (OSError, ValueError):
        return None
    for pointer in pointers:
        if not isinstance(pointer, Mapping):
            continue
        if not _pointer_is_this_section(
            pointer, plan=plan, wanted=wanted, run_id=run_id
        ):
            continue
        node = pointer.get("node")
        node = node if isinstance(node, Mapping) else {}
        return str(node.get("id") or "")
    return None


def _pointer_is_this_section(
    pointer: Mapping[str, Any], *, plan: str, wanted: str, run_id: str
) -> bool:
    """Whether one live pointer is this run's node in the wanted section.

    Matched on run, plan, executable role and section record id, so a repair or
    a second reader of the same plan is not mistaken for the landing that owns
    the declaration.
    """
    if str(pointer.get("run_id") or "") != run_id:
        return False
    node = pointer.get("node")
    node = node if isinstance(node, Mapping) else {}
    role = str(node.get("role") or pointer.get("role") or "implement")
    if role not in EXECUTABLE_SECTION_ROLES:
        return False
    if str(node.get("plan") or pointer.get("plan") or "") != plan:
        return False
    return _section_identity(node.get("section") or pointer.get("section")) == wanted


def _partial_delivery_comment(
    section: str, run_id: str, outstanding: Sequence[str]
) -> dict[str, Any]:
    """The section comment a landing writes when a sibling still owes the work.

    Idempotent by a run-derived id, so a landing retried after a failed commit
    updates one record rather than appending a second, and it names the nodes
    still to land so a reader knows what the section is waiting on.
    """
    from datetime import UTC, datetime

    waiting = ", ".join(html.escape(str(name)) for name in outstanding)
    body = (
        f"<p>Landed {html.escape(run_id)}; the section stays implementable for "
        f"{len(outstanding)} other node(s) still to land: {waiting}.</p>"
    )
    return {
        "op": "append",
        "target": "comments",
        "section": section,
        "item": {
            "id": f"c-partial-{re.sub('[^A-Za-z0-9._-]+', '-', run_id)}",
            "who": "reckon-build",
            "when": datetime.now(UTC).isoformat(),
            "body": body,
        },
    }


def _head_is_on_the_primary_branch(checkout: Path, head: str) -> dict[str, Any]:
    """Answer whether ``head`` has reached the primary branch this checkout lands to.

    A section reads done only once its code is on the branch every reader takes
    it from, so the question is asked of the remote through the module that
    pushes there rather than of the local branch, which can carry a commit no
    reader has. ``landed`` is ``True`` or ``False`` when the question could be
    asked and ``None`` when it could not, and ``cause`` names why.

    A checkout that configures no remote has no remote branch to be off, so its
    own branch is the primary a landing would have moved — the same fallback the
    landing reader takes. An unreadable remote is not evidence that the work
    landed, so it answers ``None`` rather than ``True``.
    """
    from reckon.crew import merge as merge_module

    answer: dict[str, Any] = {
        "landed": None,
        "head": str(head or ""),
        "remote": "origin",
        "branch": "",
        "cause": None,
        "detail": "",
    }
    if not answer["head"]:
        answer["cause"] = "no_head"
        return answer
    try:
        remote = merge_module.head_on_remote_branch(checkout, answer["head"])
    except (merge_module.MergeError, OSError) as exc:
        answer["cause"] = "unreadable"
        answer["detail"] = str(exc)
        return answer
    answer["remote"] = str(remote.get("remote") or "origin")
    answer["branch"] = str(remote.get("branch") or "")
    answer["cause"] = remote.get("cause")
    if remote.get("on_branch") is not None:
        answer["landed"] = bool(remote.get("on_branch"))
        return answer
    if remote.get("cause") == merge_module.REMOTE_UNCONFIGURED:
        try:
            branch = merge_module._current_branch(checkout)
            primary = merge_module._rev_parse(checkout, branch)
            answer["branch"] = branch
            answer["landed"] = merge_module._is_ancestor(
                checkout, answer["head"], primary
            )
        except (merge_module.MergeError, OSError) as exc:
            answer["cause"] = "unreadable"
            answer["detail"] = str(exc)
        return answer
    answer["detail"] = str(remote.get("detail") or "")
    return answer


def _section_declaration(state: Mapping[str, Any], section: str) -> tuple[str, str]:
    """The plan's declaration key for ``section``, or the reason it declares none.

    Returns ``(key, "")`` when the plan carries the section as implementable and
    ``("", reason)`` otherwise, so one reading answers both the coordinator's own
    declaration write and a landing that has to know whether there is anything
    of its own to close.

    The declaration map is read through the lookup the dispatch side owns, so
    the section a dispatch reads and the section a landing writes are matched by
    one normal form rather than two that could drift.
    """
    from reckon.crew.dispatching.measurement import section_declaration_of

    key, declared = section_declaration_of(state, section)
    if not key:
        return "", "no_declaration"
    if declared != "implementable":
        return "", "not_implementable"
    return key, ""


def _landing_declares_the_section(
    *, project: str, plan: str, section: str, checkout: Path
) -> bool:
    """Whether a landing on this section has a declaration of its own to write.

    A landing that carries a head onto the primary branch declares the section
    it delivered, but only a section the plan still carries as implementable.
    A plan that does not declare the section — a repository whose plan the
    fixture or the author never gave one — leaves the landing nothing to close,
    which is the same reading the promotion's own declaration takes, so the
    landing records the declaration where there is one and writes nothing where
    there is not.
    """
    if not (project and plan and section):
        return False
    from reckon._schema import is_section_identity

    if not is_section_identity(section_record_id(section)):
        return False
    try:
        state, _version = _store.read_plan(
            project, plan, checkout, artifact_type="plan"
        )
    except (OSError, ValueError):
        return False
    key, refused = _section_declaration(state, section)
    return bool(key) and not refused


def _close_a_landed_section(
    *,
    project: str,
    plan: str,
    section: str,
    run_id: str,
    checkout: Path,
    verdict: str,
    head: str = "",
) -> dict[str, Any]:
    """Record the landed run's section done now that its landing has committed.

    The declaration is written after the landing's own commit rather than
    inside it. A landing's plan write is rolled back when the landing is
    refused, and a declaration carried in that write is byte-identical to the
    one a coordinator's own declaration write produces — rolling it back would
    take the coordinator's accepted write with it, and keeping it would leave a
    refused landing having recorded a declaration. Writing it after the commit
    removes the plan write from that collision: a refused landing writes no
    declaration because it never reaches this step, and a coordinator who wrote
    the declaration while the landing was in flight keeps it.

    The write goes through the same edit surface a coordinator uses, so it
    passes the ordinary version check and records the receipt a later landing
    reads, and it is committed as its own commit naming the run.

    ``head`` is the revision the landing asserts. When it is named and the
    primary branch does not carry it, the declaration is left exactly as it is:
    a section reads done only once its code is on the branch every reader takes
    it from, and a promotion whose merge has not happened — or has conflicted —
    would otherwise close a section, and release the requests waiting on it,
    against a tree that lacks the work. The landing that completes the merge
    calls this again with the head it landed, which is where the declaration is
    written.
    """
    from reckon.crew.pending_landing import nodes_awaiting_landing
    from reckon.mcp_edit_plan import _edit_plan

    if not (project and plan and section and run_id):
        return {"closed": False, "reason": "no_section"}
    if str(head or "").strip():
        landing = _head_is_on_the_primary_branch(checkout, str(head).strip())
        if landing["landed"] is not True:
            return {
                "closed": False,
                "reason": (
                    "head_not_on_primary"
                    if landing["landed"] is False
                    else "primary_unreadable"
                ),
                "head": landing["head"],
                "remote": landing["remote"],
                "branch": landing["branch"],
                "cause": landing["cause"],
                "detail": landing["detail"],
            }
    own_node_id = _landing_own_node_id(
        project=project, plan=plan, section=section, run_id=run_id
    )
    if own_node_id is None:
        return {"closed": False, "reason": "not_this_runs_node"}
    try:
        state, version = _store.read_plan(project, plan, checkout, artifact_type="plan")
    except (OSError, ValueError):
        return {"closed": False, "reason": "plan_unreadable"}
    key, refused = _section_declaration(state, section)
    if refused:
        return {"closed": False, "reason": refused}
    outstanding = nodes_awaiting_landing(
        project, plan, section, node_id=own_node_id, run_id=run_id
    )
    from reckon.crew.section_obligations import section_carries_partial_delivery

    if not outstanding and section_carries_partial_delivery(state, key, run_id):
        # The coordinator judged this run's delivery partial. Its landing is
        # already recorded; declaring the section done would override that
        # judgement and read the remaining work as finished.
        return {
            "closed": False,
            "partial": True,
            "section": key,
            "outstanding": [],
            "recorded_partial": True,
            "committed": False,
        }
    if outstanding:
        subject = f"partial({run_id}): section {key} stays open"
        ops = [_partial_delivery_comment(key, run_id, outstanding)]
        body_text = (
            "Record the landing as a partial delivery: a sibling node of the "
            "section was dispatched while this landing was in flight, so the "
            "section stays implementable until that node lands."
        )
    else:
        subject = f"close({run_id}): section {key} done"
        ops = [{"op": "set", "path": f"section_declarations.{key}", "value": "done"}]
        body_text = (
            "Record the section done once its last node's landing has "
            "committed, so the plan's impl moves with the run that closed it."
        )
    try:
        _edit_plan(
            project,
            plan,
            ops,
            version,
            checkout_path=str(checkout),
        )
    except (OSError, ValueError) as exc:
        return {"closed": False, "reason": f"write refused: {exc}"}
    path = _store._resolve_html_file(project, plan, checkout, artifact_type="plan")
    try:
        commit = _commit_landing_writes(
            run_id=run_id,
            verdict=verdict,
            checkout=checkout,
            paths=[path],
            subject=subject,
            body=body_text,
        )
    except CrewError as exc:
        return {"closed": not outstanding, "committed": False, "reason": str(exc)}
    if outstanding:
        return {
            "closed": False,
            "partial": True,
            "section": key,
            "outstanding": list(outstanding),
            "committed": bool(commit.get("committed")),
        }
    return {
        "closed": True,
        "section": key,
        "committed": bool(commit.get("committed")),
    }


def _landing_comment_update(
    state: Mapping[str, Any],
    *,
    section: str,
    run_id: str,
    narrative: str,
    author: str,
    when: str,
) -> tuple[dict[str, Any], str, dict[str, str], dict[str, Any] | None]:
    """Prepare one idempotent comment append without changing the input state."""
    anchor = section_anchor(section)
    comment = {
        "id": f"{RUN_COMMENT_PREFIX}{re.sub(r'[^A-Za-z0-9._-]+', '-', run_id)}",
        "who": author,
        "when": when,
        "body": f"<p>{html.escape(narrative)}</p>",
    }
    comments = {
        key: list(items) for key, items in (state.get("comments") or {}).items()
    }
    items = comments.setdefault(anchor, [])
    existing = next(
        (item for item in items if str(item.get("id") or "") == comment["id"]),
        None,
    )
    if existing is None:
        items.append(comment)
    elif html.unescape(str(existing.get("body") or "")) != html.unescape(
        comment["body"]
    ):
        items[items.index(existing)] = {**existing, **comment}
    payload = {**state, "comments": comments}
    if str(state.get("status") or "").strip().lower() in {"draft", "pending"}:
        payload["status"] = "in-progress"
    return payload, anchor, comment, existing


def _record_landing_comment(
    *,
    project: str,
    plan: str,
    section: str,
    run_id: str,
    narrative: str,
    author: str,
    when: str,
    root: str | Path | None,
    worker_tree: Path | None = None,
    worker_commits: Iterable[str] = (),
    landing: str = "",
) -> dict[str, Any]:
    """Append one idempotent section comment for a promoted run.

    A run whose manifest declares a ``landing:`` line lands that line as the
    comment body through the versioned write below, so its record reaches the
    plan as an ordinary versioned edit and never depends on a git merge of the
    plan HTML. The worker-authored deferral then does not apply: a worker that
    writes a ``landing:`` line does not edit the plan, so there is no
    merge-borne duplicate for promotion to leave alone.

    When the run's own worker already wrote the landing record — under this
    same run-derived comment id, in its own committed plan — nothing is
    appended, so promotion leaves the plan file untouched and the merge that
    brings the worker's record in does not collide on the duplicate id.

    The append is also where a plan's first landing moves it out of ``draft``
    or ``pending``: that status flip rides in the same versioned write, so a
    plan that was never started stops reading as unstarted the moment work
    lands on it. ``status`` is a metadata scalar, so the flip never re-stales
    a design review.
    """
    landing = str(landing).strip()
    narrative = str(narrative).strip()
    body_text = landing or narrative
    if not body_text or not plan:
        return {"recorded": False, "reason": "empty_narrative"}
    worker_recorded: bool | None = None
    for _attempt in range(4):
        state, version = _store.read_plan(project, plan, root, artifact_type="plan")
        if not state or state.get("type") != "plan":
            return {"recorded": False, "reason": "plan_unavailable"}
        payload, anchor, comment, existing = _landing_comment_update(
            state,
            section=section,
            run_id=run_id,
            narrative=body_text,
            author=author,
            when=when,
        )
        comment_id = comment["id"]
        desired_body = comment["body"]
        started = payload.get("status") != state.get("status")
        if worker_recorded is None:
            worker_recorded = bool(
                not landing
                and worker_tree
                and _worker_authored_landing_record(
                    tree=worker_tree,
                    commits=worker_commits,
                    project=project,
                    plan=plan,
                    comment_id=comment_id,
                )
            )
        if existing is not None:
            if worker_recorded:
                return {
                    "recorded": False,
                    "comment_id": comment_id,
                    "section": anchor,
                    "reason": "worker_authored_landing_record",
                }
            # The store round-trips the body through HTML, so the text read back
            # has its entities decoded (``run&apos;s`` returns as ``run's``)
            # while ``desired_body`` is the escaped form. Comparing the raw
            # strings makes an identical narrative look different the moment it
            # carries an apostrophe, which makes an interrupted landing
            # unretryable: the row is rolled back but the plan comment is not,
            # and every re-promotion then refuses a narrative it already wrote.
            # Compare the unescaped text on both sides so the same narrative
            # always matches however the store happens to encode it.
            existing_body = html.unescape(str(existing.get("body") or ""))
            requested_body = html.unescape(desired_body)
            if existing_body != requested_body:
                # The committed ledger row is the record of the promotion, so a
                # run that already holds one is finishing the cleanup an
                # interrupted promotion left behind, not promoting again. The
                # narrative was pinned by the promotion that wrote the comment,
                # and a later call's narrative that differs from it is reported
                # beside the receipt rather than raised as a refusal, which
                # would leave the live pointer and the worktree for a reader to
                # clear by hand.
                #
                # No row means no promotion recorded that text: the attempt
                # that wrote it wrote the comment before the row, and its row
                # write was rolled back, so the comment is the only trace of a
                # landing that never committed. Nothing recorded that narrative
                # and nothing pins it, so recording it now would defend a
                # promotion that does not exist. Replace it with the narrative
                # being promoted, keeping the comment's id so a retry lands
                # rather than repeating wording its author cannot reconstruct.
                if not _ledger_holds_row(project, root, run_id, unreadable=False):
                    superseded = _strip_tags(str(existing.get("body") or ""))
                    try:
                        _store.write_plan(
                            project,
                            plan,
                            payload,
                            version,
                            root,
                            artifact_type="plan",
                        )
                    except _store.VersionConflict:
                        continue
                    return {
                        "recorded": True,
                        "comment_id": comment_id,
                        "section": anchor,
                        "already_recorded": False,
                        "superseded_narrative": superseded,
                        **({"status": "in-progress"} if started else {}),
                    }
                # Both sides go to the stripper as they were written: it
                # unescapes once, so a narrative that names an entity in its
                # own text keeps it. Feeding it the already-unescaped forms
                # above would decode such a narrative twice.
                kept_narrative = _strip_tags(str(existing.get("body") or ""))
                requested_narrative = _strip_tags(desired_body)
                return {
                    "recorded": False,
                    "comment_id": comment_id,
                    "section": anchor,
                    "reason": "different_narrative",
                    "finished_cleanup": True,
                    "kept_narrative": kept_narrative,
                    "requested_narrative": requested_narrative,
                    "note": (
                        "finished an earlier promotion's cleanup: the landing "
                        "comment keeps the narrative that promotion recorded "
                        f"({kept_narrative!r}), which differs from the one "
                        f"requested ({requested_narrative!r})"
                    ),
                }
            return {
                "recorded": True,
                "comment_id": comment_id,
                "section": anchor,
                "already_recorded": True,
                **(
                    {
                        "finished_cleanup": True,
                        "note": "finished an earlier promotion's cleanup",
                    }
                    if _ledger_holds_row(project, root, run_id)
                    else {}
                ),
            }
        if worker_recorded:
            return {
                "recorded": False,
                "comment_id": comment_id,
                "section": anchor,
                "reason": "worker_authored_landing_record",
            }
        try:
            _acquire_branch_write(Path(root) if root is not None else None)
            scope = _BRANCH_WRITES.get()
            if scope is not None and not scope.get("plan_checked"):
                _branch_plan_text_edits().update(
                    _refuse_unrelated_plan_edit(
                        project=project,
                        plan=plan,
                        root=root,
                        checkout=Path(root) if root is not None else None,
                    )
                )
                scope["plan_checked"] = True
            _store.write_plan(
                project, plan, payload, version, root, artifact_type="plan"
            )
        except _store.VersionConflict:
            continue
        # The status is reported only when this write flipped it, so a landing
        # that left an authored status alone returns the result shape every
        # caller already reads.
        return {
            "recorded": True,
            "comment_id": comment_id,
            "section": anchor,
            "already_recorded": False,
            **({"status": "in-progress"} if started else {}),
        }
    raise CrewError(
        f"could not record landing comment for plan {plan!r}: "
        "the plan changed during four consecutive write attempts"
    )


_OPEN_OPERATION_MARKERS: tuple[tuple[str, str], ...] = (
    ("MERGE_HEAD", "merge"),
    ("rebase-merge", "rebase"),
    ("rebase-apply", "rebase"),
    ("CHERRY_PICK_HEAD", "cherry-pick"),
    ("REVERT_HEAD", "revert"),
)


def _open_operation_state(checkout: Path) -> str | None:
    """The git operation the checkout has open, or ``None`` when none has.

    Promotion commits the stores it writes into the checkout's index. An open
    merge, rebase, cherry-pick or revert means another session is mid-operation there:
    a landing commit would move that operation's first parent under it and a
    whole-index commit could take its staged work. The marker path is resolved
    with ``git rev-parse --git-path`` so a linked worktree, whose ``.git`` is a
    file, is read at its own git directory rather than a ``.git/`` that does
    not exist.
    """
    for marker, description in _OPEN_OPERATION_MARKERS:
        resolved = _worktree_git_paths(checkout, "rev-parse", "--git-path", marker)
        if not resolved:
            continue
        candidate = Path(resolved[0])
        if not candidate.is_absolute():
            candidate = checkout / candidate
        if candidate.exists():
            return description
    return None


def _require_committable_checkout(checkout: Path | None, run_id: str) -> None:
    """Refuse before writing when the checkout cannot host the landing commit.

    Promotion writes two tracked stores (the ledger row and the plan landing
    comment) and commits them as one landing. A checkout that is not a git
    worktree cannot host that commit, and one with an open merge, rebase,
    cherry-pick or revert is owned by another operation, so promotion refuses here,
    before either store is written, rather than writing stores it could not
    commit or committing into a peer's operation.
    """
    if checkout is None:
        raise CrewError(
            f"run {run_id!r} cannot be promoted: no checkout is known for it, "
            "so the landing commit would have nowhere to land; promotion "
            "refuses before writing either store"
        )
    probe = _git(checkout, "rev-parse", "--is-inside-work-tree", check=False)
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        raise CrewError(
            f"run {run_id!r} cannot be promoted: the checkout {checkout} is not "
            "a git worktree, so the ledger row and plan comment it would write "
            "could not be committed in one landing; promotion refuses before "
            "writing either store"
        )
    open_state = _open_operation_state(checkout)
    if open_state is not None:
        raise CrewError(
            f"run {run_id!r} cannot be promoted: the checkout {checkout} has an "
            f"open {open_state} in progress, so the landing commit would write "
            "into an operation another session may be concluding; promotion "
            "refuses before writing either store"
        )


def _path_differs_from_head(checkout: Path, path: Path) -> bool:
    """Whether a tracked path's working-tree content differs from HEAD.

    ``git diff --quiet`` exits 0 when the path matches HEAD and 1 when it
    differs. Any other exit is a git failure, which counts as differing so the
    path is carried into the landing commit and the failure surfaces there
    rather than silently dropping a write; a path outside the checkout cannot
    be compared and likewise counts as differing.
    """
    try:
        relative = path.resolve().relative_to(checkout.resolve()).as_posix()
    except ValueError:
        return True
    diff = _git(checkout, "diff", "--quiet", "HEAD", "--", relative, check=False)
    return diff.returncode != 0


def _plan_texts_match_outside_the_stores_own_writes(
    head_text: str, disk_text: str
) -> bool:
    """Whether two plan texts agree everywhere the plan store does not write.

    The store is the sole writer of a plan's reckon-owned content: the
    ``plan-*`` scalars and every element carrying ``data-reckon``. That marker
    declares the store's own region whatever the tag, so the admitted class is
    every ``data-reckon`` element the store writes — the section records, the
    sections such as gates, decisions, followups, questions, research and
    comments, and the landed and landing notes are examples rather than an
    exhaustive list. Every one of those is a plan-state write the store makes,
    so a change confined to them — an impl or status move, a resolved followup,
    an appended landing comment, a collapsed section's landed note, a
    re-encoded entity — is the run's own bookkeeping and is admitted. Both
    sides are read as parsed HTML and only the authored content outside those
    store-owned regions is kept; an authored prose edit, which the store never
    regenerates, survives on both sides and is the only thing that refuses.

    Parsing both sides through the same HTML reader also normalises a
    re-encoded entity, so the store's canonical re-encoding does not read as an
    authored change. A body-resident comment the working copy holds and HEAD
    does not is a landing record the store appended outside its comments
    section and is dropped before comparing, while one HEAD already carries
    survives on both sides. Whitespace between adjacent tags is not authorship
    either: removing the store's records leaves the whitespace that held them,
    so it is collapsed rather than read as a change, while text inside a tag is
    untouched so prose edits still differ.
    """
    from bs4 import BeautifulSoup

    try:
        head_soup = BeautifulSoup(head_text, "html.parser")
        disk_soup = BeautifulSoup(disk_text, "html.parser")
    except Exception:  # noqa: BLE001 - unparsable text is not provably equal
        return False
    head_ids = {
        str(element.get("data-id") or "") for element in head_soup.select(".r-comment")
    }
    # A body-resident comment the store appended for this landing is not
    # authored, so drop disk elements HEAD does not already carry.
    for element in disk_soup.select(".r-comment"):
        if str(element.get("data-id") or "") not in head_ids:
            element.decompose()
    for soup in (head_soup, disk_soup):
        _strip_store_owned_content(soup)
    return _collapse_inter_tag(str(head_soup)) == _collapse_inter_tag(str(disk_soup))


def _plan_differs_only_by_the_stores_own_writes(
    checkout: Path, plan_file: Path
) -> bool:
    """Whether the plan file's working copy differs from HEAD only by writes
    the plan store itself makes.

    Reads HEAD and the working copy, then defers to
    `_plan_texts_match_outside_the_stores_own_writes`, which holds the
    comparison and the class of changes it admits.
    """
    try:
        relative = plan_file.resolve().relative_to(checkout.resolve()).as_posix()
    except ValueError:
        return False
    head = _git(checkout, "show", f"HEAD:{relative}", check=False)
    if head.returncode != 0:
        return False
    try:
        disk_text = plan_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return _plan_texts_match_outside_the_stores_own_writes(head.stdout, disk_text)


_RECORD_ATTRIBUTES = _store.PLAN_BOOKKEEPING_ATTRIBUTES


def _strip_store_owned_content(soup) -> None:
    """Remove the plan store's regenerate-from-state content in place.

    Leaves only authored prose: the ``plan-*`` scalars and every element the
    store marks as its own region are detached, so a difference that survives
    is one the store does not own. Every element carrying ``data-reckon`` is
    such a region, whatever its tag — the section records, the sections such
    as gates, decisions, followups, questions, research and comments, and the
    landed and landing notes are examples rather than an exhaustive list.
    """
    for meta in soup.find_all("meta"):
        if (meta.get("name") or "").lower().startswith("plan-"):
            meta.decompose()
    for element in soup.select("[data-reckon]"):
        element.decompose()
    for element in soup.find_all(True):
        for attribute in list(element.attrs):
            if attribute in _RECORD_ATTRIBUTES or attribute.startswith(
                "data-capability-"
            ):
                del element[attribute]


def _collapse_inter_tag(text: str) -> str:
    """Drop whitespace that sits directly between a closing and an opening tag."""
    return re.sub(r"(?<=>)\s+(?=<)", "", text)


def _verified_plan_text_projection(checkout: Path, plan_file: Path) -> str | None:
    """Project verified pending prose out while retaining current bookkeeping."""
    relative = plan_file.resolve().relative_to(checkout.resolve()).as_posix()
    head = _git(checkout, "show", f"HEAD:{relative}", check=False)
    if head.returncode:
        return None
    disk = plan_file.read_text(encoding="utf-8")
    if not _store.recorded_plan_text_write(plan_file, head.stdout, disk):
        return None
    authored, slots = _store.plan_text_projection(disk)
    committed, _head_slots = _store.plan_text_projection(head.stdout)
    prefix = len(os.path.commonprefix([authored, committed]))
    suffix = len(
        os.path.commonprefix([authored[prefix:][::-1], committed[prefix:][::-1]])
    )
    source_end, target_end = len(authored) - suffix, len(committed) - suffix
    changes = difflib.SequenceMatcher(
        None, authored[prefix:source_end], committed[prefix:target_end], autojunk=False
    )
    operations = [("equal", 0, prefix, 0, prefix)]
    operations.extend(
        (kind, left + prefix, right + prefix, start + prefix, end + prefix)
        for kind, left, right, start, end in changes.get_opcodes()
    )
    operations.append(("equal", source_end, len(authored), target_end, len(committed)))
    placements = []
    for offset, content in slots:
        mapped = next(
            (
                target_start + offset - source_start
                for kind, source_start, source_end, target_start, _target_end in operations
                if kind == "equal" and source_start <= offset <= source_end
            ),
            None,
        )
        if mapped is None:
            for _kind, source_start, source_end, target_start, target_end in operations:
                if offset == source_start:
                    mapped = target_start
                    break
                if offset == source_end:
                    mapped = target_end
                    break
        if mapped is None:
            raise CrewError(
                f"cannot separate a store-owned region from pending prose in {plan_file}"
            )
        placements.append((mapped, content))
    projected = committed
    for offset, content in reversed(placements):
        projected = projected[:offset] + content + projected[offset:]
    if _store.plan_text_projection(projected)[0] != committed:
        raise CrewError(f"cannot preserve the authored content of HEAD for {plan_file}")
    return projected


def _the_store_made_the_authored_change(checkout: Path, plan_file: Path) -> bool:
    """Whether the plan's authored content was changed by a plan-state write.

    A state write that inserts a section, or replaces a section's title or body,
    changes markup outside the store's ``data-reckon`` regions, so the diff
    above cannot recognise it. The store records the authored transition it made
    when it writes such a state change, and that record is the provenance a
    landing reads: the disk content is one the store produced from HEAD's. A
    later edit by anyone else changes the authored content again and no longer
    matches the recorded destination, so the refusal stands.
    """
    try:
        relative = plan_file.resolve().relative_to(checkout.resolve()).as_posix()
    except ValueError:
        return False
    head = _git(checkout, "show", f"HEAD:{relative}", check=False)
    if head.returncode:
        return False
    disk = plan_file.read_text(encoding="utf-8", errors="replace")
    return _store.recorded_plan_text_write(
        plan_file, head.stdout, disk, authorship="state"
    )


def _refuse_unrelated_plan_edit(
    *,
    project: str,
    plan: str,
    root: str | Path | None,
    checkout: Path,
) -> dict[Path, str]:
    """Refuse a landing while the plan file carries an unrelated uncommitted
    change that the landing commit would sweep in.

    Runs before the landing writes either store, so a refused promotion leaves
    neither a ledger row nor a plan comment for the next promotion to read as
    an unrelated edit. A plan whose working copy matches HEAD, or differs only
    by the store's own writes, passes untouched.
    """
    if not str(plan):
        return {}
    plan_file = _store._resolve_html_file(
        project, str(plan), root, artifact_type="plan"
    )
    if plan_file is None or not _path_differs_from_head(checkout, plan_file):
        return {}
    if _plan_differs_only_by_the_stores_own_writes(checkout, plan_file):
        return {}
    if _the_store_made_the_authored_change(checkout, plan_file):
        return {}
    if _verified_plan_text_projection(checkout, plan_file) is not None:
        relative = plan_file.resolve().relative_to(checkout.resolve()).as_posix()
        staged = _git(
            checkout, "diff", "--cached", "--quiet", "--", relative, check=False
        )
        if staged.returncode:
            raise CrewError(
                f"{plan_file} has staged changes; unstage the pending prose before promotion"
            )
        return {plan_file: plan_file.read_text(encoding="utf-8")}
    raise CrewError(
        f"the plan file {plan_file} carries an uncommitted change that is not a "
        "plan-state write the store made (an impl or status move, a resolved "
        "followup or other section record, an appended landing comment, a "
        "version stamp or the store's own re-encoding); the refused difference "
        "is authored content outside those store-owned regions, so refusing to "
        "sweep it into the landing commit. Commit or discard the unrelated "
        "edit, then re-promote."
    )


def _plan_comment_store_path(
    *,
    project: str,
    plan: str,
    comment: Mapping[str, Any],
    root: str | Path | None,
    checkout: Path,
) -> list[Path]:
    """The tracked plan path a landing comment carries into the commit.

    The ledger path is never returned here: a caller that appended a newly
    recorded row adds it explicitly, while the already-landed branch rewrote
    no ledger of its own.

    A newly recorded comment always wrote the plan file, so the file is
    returned. An idempotent retry usually leaves the plan file unchanged and
    returns empty, but not when an earlier attempt recorded the comment and
    then failed to commit it: the comment reads as already recorded from the
    plan on disk while the file still differs from HEAD, so leaving it out
    would strand the landing's own write as uncommitted state. The fact that
    decides inclusion is therefore whether the file differs from HEAD, not
    whether this call recorded it.
    """
    if not str(plan) or not comment.get("recorded"):
        return []
    plan_file = _store._resolve_html_file(
        project, str(plan), root, artifact_type="plan"
    )
    if plan_file is None:
        return []
    if comment.get("already_recorded") and not _path_differs_from_head(
        checkout, plan_file
    ):
        return []
    return [plan_file]


def _restore_landing_writes(
    checkout: Path,
    paths: Sequence[Path],
    *,
    on_stale_removed: Callable[[Path, float], None] | None = None,
    expected_contents: Mapping[Path, bytes] | None = None,
) -> dict[str, bool]:
    """Best-effort reversal of a refused landing's uncommitted store writes.

    Each path promotion wrote returns to its committed state: tracked paths
    are restored from HEAD; a path absent from HEAD (created by this
    promotion) is dropped from the index and, once its entry is gone, from the
    working tree. Recovery is best-effort because the refusal that triggers it
    (a stuck index or other git failure) can itself block these git calls.

    The whole-path restore writes the index, so it runs through
    :func:`reckon.crew.merge._run_waiting_out_a_held_index_lock` under the
    staging bound: a lock a peer releases in a moment is waited out, and the
    landing writes are unstaged and their tracked content restored rather than
    abandoned to the lock. Both index operations — the restore of the paths
    HEAD carries and the index drop of the paths it does not — are one step, so
    a rollback of any number of writes spends one bound rather than one per
    path. Only a lock that outlasts the bound reaches the index-free fallback,
    which settles each path without taking the lock: a path HEAD carries is
    rewritten in the working tree from HEAD's blob, read through plumbing that
    takes no index lock, and a path HEAD never carried is dropped from the
    index and unlinked once the entry is gone. A path the fallback cannot
    restore — the index still stages a change at it, or git cannot read its
    blob or write its file — keeps its landing write and is named in the
    refusal, so a caller sees which file to restore before re-promoting. What a
    refusal never leaves behind is a staged entry the run's own commit did not
    cover.

    The result is a per-path report keyed by the path as written: True for a
    path that no longer carries the landing write — restored from HEAD, or
    dropped because HEAD never had it, with nothing of it staged — and False
    for one whose write survives. A caller reporting a store it wrote reads
    this to tell a row that survived the rollback from one the rollback
    reverted.

    A rollback that cleared a lock proven stale names it, and the age it stood
    for, through ``on_stale_removed``: the index is shared, so a caller is left
    no trace of why a lock disappeared unless the clearing is recorded here.
    The default states it on stderr, which is where a caller with no run record
    of its own can still read it.

    A caller supplying expected contents owns only those exact bytes. A path
    changed since that snapshot keeps its working file and staging, and reads
    as unrestored in the receipt. The outer plan snapshot then preserves the
    other writer's state instead of rolling it back with this landing.
    """
    tracked: list[Path] = []
    created: list[Path] = []
    unsettled: dict[str, bool] = {}
    for path in paths:
        if expected_contents is not None and path in expected_contents:
            try:
                unchanged = path.read_bytes() == expected_contents[path]
            except OSError:
                unchanged = False
            if not unchanged:
                unsettled[str(path)] = False
                continue
        relative = _relative_to_checkout(checkout, path)
        if relative is None:
            unsettled[str(path)] = False
        elif _git(
            checkout, "cat-file", "-e", f"HEAD:{relative}", check=False
        ).returncode:
            created.append(path)
        else:
            tracked.append(path)
    if not tracked and not created:
        return unsettled

    def revert_every_write(_attempt: int) -> subprocess.CompletedProcess:
        if tracked:
            reverted = _git(
                checkout,
                "restore",
                "--source=HEAD",
                "--staged",
                "--worktree",
                "--",
                *(str(p) for p in tracked),
                check=False,
            )
            if reverted.returncode != 0:
                return reverted
            if not created:
                return reverted
        else:
            # A path HEAD never carried cannot be restored, so this call is made
            # for the record rather than the effect: a reader of the rollback's
            # git receipts sees both steps, and the index drop below is what
            # settles the path.
            _git(
                checkout,
                "restore",
                "--source=HEAD",
                "--staged",
                "--worktree",
                "--",
                *(str(p) for p in created),
                check=False,
            )
        return _git(
            checkout,
            "rm",
            "--cached",
            "--force",
            "--",
            *(str(p) for p in created),
            check=False,
        )

    reverted, _retries = _run_waiting_out_a_held_index_lock(
        checkout,
        revert_every_write,
        attempts=_INDEX_LOCK_RETRY_ATTEMPTS,
        retry_seconds=_INDEX_LOCK_RETRY_INTERVAL_SECONDS,
        on_stale_removed=on_stale_removed or note_stale_index_lock_removal,
    )
    report = dict(unsettled)
    if reverted.returncode == 0:
        for path in tracked:
            report[str(path)] = True
        for path in created:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                report[str(path)] = False
                continue
            report[str(path)] = True
        return report
    for path in (*tracked, *created):
        report[str(path)] = _restore_one_landing_write(checkout, path)
    return report


def _relative_to_checkout(checkout: Path, path: Path) -> str | None:
    """The path as git names it inside ``checkout``, or None when it is outside.

    A path outside the checkout is not one this rollback can name on a git
    command line, so the caller reports it unrestored rather than asking git
    about a path the repository does not contain.
    """
    try:
        return Path(path).resolve().relative_to(checkout.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def _restore_one_landing_write(checkout: Path, path: Path) -> bool:
    """Settle one landing write as far as a held index lock allows.

    The whole-path restore is a single index-writing call, so a lock another
    process holds refuses it and leaves the working-tree write in place. A
    tracked path is then returned to its committed content by
    :func:`_restore_tracked_landing_write`, which rewrites the working-tree
    file from HEAD's blob without writing the index the lock protects. What
    must not survive is a staged entry, because a peer's next commit could
    take it without this run ever having committed.

    A path HEAD never carried is dropped from the index, and its file is
    removed only once the entry is confirmed gone: a lock that refuses the
    drop would otherwise leave the index staging a path no longer on disk,
    which is a commit of content a reader cannot see in the working tree.
    """
    relative = _relative_to_checkout(checkout, path)
    if relative is None:
        return False
    committed = _git(checkout, "cat-file", "-e", f"HEAD:{relative}", check=False)
    if committed.returncode == 0:
        return _restore_tracked_landing_write(checkout, path, relative)
    _git(checkout, "rm", "--cached", "--force", "--", str(path), check=False)
    if _path_has_a_staged_change(checkout, path):
        return False
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        return False
    return True


def _restore_tracked_landing_write(checkout: Path, path: Path, relative: str) -> bool:
    """Rewrite a tracked path's working tree from HEAD's blob, index untouched.

    The whole-path restore writes the index, so the lock another process holds
    has refused it; the same content is recovered here by reading HEAD's blob
    with ``git show``, which reads the object store and takes no index lock,
    and writing it over the working-tree file. The path then carries its
    committed content again, with no staged entry this run never committed.

    A path the index already carries a change for is reported unrestored rather
    than half-restored: clearing that entry needs the lock the fallback is
    running without, and rewriting only the working tree would leave the index
    staging content no reader can see. A blob git cannot read, or a file it
    cannot write, reports the path unrestored too, so the refusal names the
    file a coordinator must restore before re-promoting.
    """
    if _path_has_a_staged_change(checkout, path):
        return False
    blob = _git_blob(checkout, "HEAD", relative)
    if blob is None:
        return False
    try:
        Path(path).write_bytes(blob)
    except OSError:
        return False
    return True


def _path_has_a_staged_change(checkout: Path, path: Path) -> bool:
    """Whether the index carries a change at ``path`` against HEAD.

    A read, so it answers while another process holds the index lock. A probe
    git refuses to answer counts as a staged change, because a restore the
    rollback cannot show is not one it may claim.
    """
    diff = _git(
        checkout, "diff", "--cached", "--name-only", "--", str(path), check=False
    )
    if diff.returncode != 0:
        return True
    return bool(diff.stdout.strip())


LANDING_RECORD_NAME = "landing.json"
_LANDING_SUBJECT_PREFIXES = ("promote(", "release(")
# A landing ``git add``, ``git commit`` or rollback ``git restore`` that fails
# while another process holds the index lock is retried this many times, at this
# spacing, before the landing refuses. A peer session's commit keeps the shared
# checkout's lock for seconds at a time, so the bound is sized to outlast a lock
# held for a minute: about a minute and a quarter in all. Both are bounded so a
# lock that is never released ends in a refusal naming its age, rather than a
# wait that never ends.
_INDEX_LOCK_RETRY_ATTEMPTS = 130
_INDEX_LOCK_RETRY_INTERVAL_SECONDS = 0.5


def _index_lock_retry_bound_seconds(attempts: int, retry_seconds: float) -> float:
    """The longest a landing waits for a held index lock, in seconds."""
    return max(0, attempts - 1) * retry_seconds


def _index_lock_outlasted_bound_note(
    checkout: Path, *, attempts: int, retry_seconds: float
) -> str:
    """Name a held lock's age and the bound when a lock is what refused a step.

    Read the moment the step gives up, before the rollback runs: the rollback
    spends a bound of its own and can see the lock released, and the refusal
    must still say why the step gave up. Empty when the failure left no lock
    behind, so a staging or commit failure for any other reason keeps its own
    message.
    """
    if not _index_lock_held(checkout):
        return ""
    bound = _index_lock_retry_bound_seconds(attempts, retry_seconds)
    spacing = f"{attempts} attempts {retry_seconds:.2f}s apart"
    age = _index_lock_age_seconds(_git_dir(checkout) / "index.lock")
    if age is None:
        return (
            f" The checkout's index lock outlasted this landing's {bound:.1f}s "
            f"retry bound ({spacing})."
        )
    return (
        f" Another writer has held the checkout's index lock for {age:.1f}s, "
        f"past this landing's {bound:.1f}s retry bound ({spacing})."
    )


def _landing_record_path(run_id: str) -> Path:
    """Path of the record every landing attempt appends to in the run's home."""
    return run_dir(run_id) / LANDING_RECORD_NAME


def _head_revision(checkout: Path) -> str | None:
    """The revision HEAD resolves to, or None when git will not say."""
    result = _git(checkout, "rev-parse", "HEAD", check=False)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _append_landing_record(run_id: str, entry: Mapping[str, Any]) -> str | None:
    """Append one landing attempt to the run's ``landing.json``, best-effort.

    The record survives the rollback that motivated it: the ledger row and the
    plan comment are among the writes a refused landing takes back, so what a
    rollback did is written here, where nothing reverts it. One entry per
    attempt, appended rather than overwritten, so a run refused twice carries
    both refusals. A run directory that cannot be written answers None; a
    record that cannot be kept never replaces the landing's own outcome.
    """
    path = _landing_record_path(run_id)
    try:
        entries: list[Any] = []
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = None
            if isinstance(loaded, list):
                entries = loaded
        entries.append(dict(entry))
        _store.write_json_atomically(path, entries)
    except OSError:
        return None
    return str(path)


def _landing_record_stale_removal(run_id: str) -> Callable[[Path, float], None]:
    """A callback naming a cleared index lock, and its age, in the run's record.

    Every wait on the shared index in this module goes through one helper, and
    the helper clears a lock it has proven stale. The lock sits in a checkout
    other sessions commit to, so a clearing that leaves no trace is a write
    nobody can account for; each caller passes this, and the line it appends
    survives the rollback the clearing may precede, because the record is
    written outside the checkout the rollback restores.
    """

    def record(lock: Path, age: float) -> None:
        _append_landing_record(
            run_id,
            {
                "time": _utc_now(),
                "step": "stale_index_lock_removed",
                "lock": str(lock),
                "age_seconds": round(age, 1),
                "message": stale_index_lock_removal_line(lock, age),
            },
        )

    return record


def _record_landing_refusal(
    run_id: str,
    *,
    step: str,
    message: str,
    checkout: Path,
    rollback: Mapping[str, bool],
    head: str | None = None,
) -> str | None:
    """Record one refused landing: its step, git's message, HEAD and report.

    ``head`` is passed when the caller read HEAD before restoring, so the
    record states the revision the rollback actually ran against rather than
    one read a moment later.
    """
    return _append_landing_record(
        run_id,
        {
            "time": _utc_now(),
            "step": step,
            "message": message,
            "head": head if head is not None else _head_revision(checkout),
            "rollback": {str(path): bool(state) for path, state in rollback.items()},
        },
    )


def _newest_commit_touching_path(checkout: Path, relative: str) -> str | None:
    """The newest commit on HEAD that changed ``relative``, or None."""
    result = _git(checkout, "log", "-1", "--format=%H", "--", relative, check=False)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _commit_subject(checkout: Path, revision: str) -> str:
    """A commit's subject line, or the empty string when it cannot be read."""
    result = _git(checkout, "log", "-1", "--format=%s", revision, check=False)
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def _index_blob(checkout: Path, relative: str) -> str | None:
    """The staged blob id for ``relative``, or None when the index lacks it."""
    result = _git(checkout, "ls-files", "-s", "--", relative, check=False)
    if result.returncode != 0:
        return None
    lines = result.stdout.splitlines()
    if not lines:
        return None
    fields = lines[0].split()
    return fields[1] if len(fields) >= 2 else None


def _worktree_blob(checkout: Path, path: Path) -> str | None:
    """The blob id of a working-tree file's content, or None when it is gone."""
    if not Path(path).is_file():
        return None
    result = _git(checkout, "hash-object", "--", str(path), check=False)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _staged_reversals(checkout: Path) -> list[dict[str, str]]:
    """Staged paths that undo an earlier landing, with the commit each reverses.

    Read before a landing stages, so a checkout left holding an earlier
    landing's paths staged in reverse — by a racing rollback or a peer's git
    command — is reported at the next landing rather than staged over. Only
    staged changes are read: an uncommitted edit to a landed plan file is
    ordinary peer work. A staged path is a reversal of the newest commit on
    HEAD that wrote it when that commit is a reckon landing — a ``promote(`` or
    ``release(`` subject — and the staged content is exactly what the path held
    in that commit's parent, or the path is staged as deleted and the parent
    did not have it.
    """
    listing = _git(checkout, "diff", "--cached", "--name-only", check=False)
    if listing.returncode != 0:
        return []
    reversals: list[dict[str, str]] = []
    for relative in sorted(
        {line.strip() for line in listing.stdout.splitlines() if line.strip()}
    ):
        landing = _newest_commit_touching_path(checkout, relative)
        if landing is None:
            continue
        subject = _commit_subject(checkout, landing)
        if not subject.startswith(_LANDING_SUBJECT_PREFIXES):
            continue
        staged = _index_blob(checkout, relative)
        parent = _blob_id(checkout, f"{landing}^", relative)
        if staged is None:
            if parent is None:
                reversals.append(
                    {"path": relative, "commit": landing, "subject": subject}
                )
            continue
        if parent is not None and staged == parent:
            reversals.append({"path": relative, "commit": landing, "subject": subject})
    return reversals


def _landing_path_mismatches(
    checkout: Path, targets: Sequence[Path]
) -> list[dict[str, Any]]:
    """Paths whose HEAD, index and working-tree blobs do not all agree.

    Read once per path after the landing commit returns, so a revert made
    inside the landing's own process — a hook or a wrapper that rewrites a
    written path after git returns — is reported rather than silently left in
    the checkout. A path whose three blobs agree is not reported.
    """
    mismatched: list[dict[str, Any]] = []
    for path in targets:
        try:
            relative = Path(path).resolve().relative_to(checkout.resolve()).as_posix()
        except (OSError, ValueError):
            continue
        head = _blob_id(checkout, "HEAD", relative)
        index = _index_blob(checkout, relative)
        worktree = _worktree_blob(checkout, path)
        if head == index == worktree:
            continue
        mismatched.append(
            {"path": relative, "head": head, "index": index, "worktree": worktree}
        )
    return mismatched


LANDING_ROLLBACK_ATTRIBUTE = "landing_rollback"


@contextmanager
def _report_written_ledger_row(
    run_id: str,
    *,
    ledger_path: str | Path | None = None,
    row_present: Callable[[], bool] | None = None,
):
    """Keep the append receipt visible when a later landing operation fails.

    The append returning is not the row being present: a landing that fails
    commits, then rolls its own writes back, reverts the ledger to HEAD and
    takes the appended row with it. So the receipt states which of the two
    states the row is in, and the branch is decided by what the rollback
    reported for the ledger path together with reading the row back from the
    ledger this promotion resolved — never by the fact that the append
    returned. The already-written wording warns against re-promotion, which is
    correct only while the row survives it; when the rollback reverted the
    row, re-promotion is the recovery once the landing failure is resolved.

    Exceptions escaping this span lose their type, which is safe only while no
    typed exception handler can be reached by an exception raised within it.
    """
    try:
        yield
    except Exception as exc:
        if _ledger_row_was_rolled_back(exc, ledger_path, row_present):
            raise CrewError(
                f"the ledger row for run {run_id!r} was written and has been "
                f"rolled back with {ledger_path}; re-promote once the landing "
                f"failure is resolved. Landing or cleanup failed: {exc}"
            ) from exc
        raise CrewError(
            f"the ledger row for run {run_id!r} is already written; "
            f"do not re-promote. Landing or cleanup failed: {exc}"
        ) from exc


def _ledger_row_was_rolled_back(
    exc: BaseException,
    ledger_path: str | Path | None,
    row_present: Callable[[], bool] | None,
) -> bool:
    """Whether a failing landing reverted the ledger row it had appended.

    Two facts, and neither alone is enough. The rollback's own per-path report
    says whether it returned this ledger path to HEAD, which is why the append
    returning proves nothing; the row read back from the ledger the promotion
    resolved says whether the row a reader will open is actually there. A
    report that preserved the path, or a read-back that finds the row, keeps
    the already-written wording. Anything unreadable counts as present, so the
    receipt never claims a rollback it cannot show.
    """
    if ledger_path is None or row_present is None:
        return False
    report = getattr(exc, LANDING_ROLLBACK_ATTRIBUTE, None)
    if not isinstance(report, Mapping):
        return False
    target = _resolved_path_key(ledger_path)
    reverted = next(
        (
            bool(state)
            for path, state in report.items()
            if _resolved_path_key(path) == target
        ),
        False,
    )
    if not reverted:
        return False
    return row_present() is False


def _resolved_path_key(path: str | Path) -> str:
    """A path's absolute form, so a report key and a lookup resolve together."""
    try:
        return str(Path(path).expanduser().resolve())
    except (OSError, ValueError):
        return str(path)


def _unrestored_landing_writes(rollback: Mapping[str, bool]) -> str:
    """Name the landing writes a rollback could not return to their committed state.

    The refusal keeps its own message and appends this clause, so a coordinator
    reading the receipt alone learns which files still carry a landing write and
    must be restored before re-promoting. An unreadable report names nothing,
    because a path the rollback did not claim is not one this clause can point
    a reader at.
    """
    unrestored = sorted(
        str(path) for path, restored in (rollback or {}).items() if not restored
    )
    if not unrestored:
        return ""
    return (
        " These landing writes could not be restored and still carry their "
        "landing content in the working tree: " + ", ".join(unrestored)
    )


def _landing_refusal(message: str, rollback: Mapping[str, bool]) -> CrewError:
    """A refused landing commit that carries its rollback's per-path report.

    The receipt around the landing decides which state the appended row is in
    from this report, so it must travel with the refusal rather than be
    recomputed: only the rollback knows which restore calls git refused.
    """
    error = CrewError(message)
    setattr(error, LANDING_ROLLBACK_ATTRIBUTE, dict(rollback))
    return error


def _ledger_holds_row(
    project: str,
    root: str | Path | None,
    run_id: str,
    *,
    unreadable: bool = True,
) -> bool:
    """Whether the ledger holds this run's row, read without other runs.

    Either source carries the run's record, so either one proves it. A
    promotion appends the run's own document under ``runs/``, and a row the
    aggregate carries without one is read as the run's record by the promotion
    path and returned by the ledger's own reader; the two shapes are one
    record kept in two places, not a disagreement between them. A document that
    cannot be read, or an aggregate that cannot be, proves neither and answers
    ``unreadable``.

    The default suits a receipt, which must not claim a rollback it cannot show
    and so treats an unprovable row as present; a caller deciding whether a
    promotion already landed passes False, because an unproven row must not
    stand in for one.
    """
    try:
        data, _version = ledger.load_aggregate(project, root=root)
    except (OSError, ValueError, _store.CorruptEnvelopeError, ledger.LedgerError):
        return unreadable
    if any(str(item.get("run_id") or "") == run_id for item in data["runs"]):
        return True
    try:
        ledger.run_path(project, run_id, root).stat()
    except FileNotFoundError:
        return False
    except OSError:
        return unreadable
    return True


def _discard_run_store_row(run_id: str) -> bool:
    """Drop the run store row a refused landing inserted, so a retry can write it.

    The store indexes the committed ledger, so a run whose landing never
    committed has no row to keep — and leaving one behind makes the retry's
    insert collide with the row the refused attempt wrote instead of
    re-recording the run. The index has no delete of its own, so the row and
    its detail row are removed directly against the store's declared tables.
    Best-effort: the refusal that triggers this is the caller's outcome, and a
    store this cannot reach must not replace it.
    """
    import sqlite3

    from reckon import run_store

    store = run_store.store_path()
    if not store.is_file():
        return False
    try:
        connection = sqlite3.connect(str(store))
    except sqlite3.Error:
        return False
    try:
        with connection:
            connection.execute(
                'DELETE FROM "run_details" WHERE "run_id" = ?', (run_id,)
            )
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'landed_runs'"
            ).fetchone():
                connection.execute(
                    'DELETE FROM "landed_runs" WHERE "run_id" = ?', (run_id,)
                )
            removed = connection.execute(
                'DELETE FROM "runs" WHERE "run_id" = ?', (run_id,)
            )
        return bool(removed.rowcount)
    except sqlite3.Error:
        return False
    finally:
        connection.close()


def _report_landing_check(landing: Mapping[str, Any]) -> dict[str, Any]:
    """Print a landing's self-check on stderr and return it for the receipt.

    A reversal another session staged and a post-commit mismatch both leave the
    checkout wrong while the landing itself succeeded, so they are written to
    stderr where whoever ran the landing sees them, and carried on the receipt
    for a caller that reads the payload instead. A mismatch rolls nothing back
    and changes no exit status: the commit has landed. A landing that performed
    no check at all — a no-change write, a landing whose caller passed no
    result — reports nothing.

    Every landing sites through this, not only the promotion paths: a release
    outcome lands through the same owner and its check would otherwise be
    recorded in ``landing.json`` and read by nobody.
    """
    check = landing.get("landing_check") if isinstance(landing, Mapping) else None
    if not isinstance(check, Mapping):
        return {}
    for reversal in check.get("reversals") or ():
        print(
            f"landing check: {reversal.get('path')} is staged in reverse of "
            f"{reversal.get('commit')} ({reversal.get('subject')})",
            file=sys.stderr,
        )
    for mismatch in check.get("mismatched") or ():
        print(
            f"landing check: {mismatch.get('path')} differs after commit "
            f"(head={mismatch.get('head')} index={mismatch.get('index')} "
            f"worktree={mismatch.get('worktree')})",
            file=sys.stderr,
        )
    return dict(check)


def _stage_landing_writes(
    run_id: str, checkout: Path, targets: Sequence[Path]
) -> subprocess.CompletedProcess:
    """Stage the landing writes, waiting out a briefly held index lock.

    The single ``git add`` a landing makes is the step a peer's transient
    ``index.lock`` turns into a refused landing, so it runs through
    :func:`reckon.crew.merge._run_waiting_out_a_held_index_lock`: the add is
    retried while the checkout holds its ``index.lock``, for a bounded number of
    attempts, and every retry is appended to the run's landing record so a
    landing that waited says how often. A lock the wait proves stale is cleared
    by the same helper, and the clearing is appended to that record too, naming
    the lock and the age it stood for. A failure that left no lock behind, and
    a lock that outlasts the attempts, return the failing result unchanged for
    the caller to refuse on.
    """

    def record_retry(attempt: int, result: subprocess.CompletedProcess) -> None:
        _append_landing_record(
            run_id,
            {
                "time": _utc_now(),
                "step": "stage_retry",
                "attempt": attempt,
                "message": result.stderr.strip() or result.stdout.strip(),
            },
        )

    staged, _retries = _run_waiting_out_a_held_index_lock(
        checkout,
        lambda _attempt: _git(
            checkout, "add", "--", *(str(p) for p in targets), check=False
        ),
        attempts=_INDEX_LOCK_RETRY_ATTEMPTS,
        retry_seconds=_INDEX_LOCK_RETRY_INTERVAL_SECONDS,
        on_retry=record_retry,
        on_stale_removed=_landing_record_stale_removal(run_id),
    )
    return staged


def _remove_text_landing_comment(path: Path, before: str, run_id: str) -> None:
    """Restore the captured comments section, retaining concurrent content."""
    from bs4 import BeautifulSoup

    from reckon import _plan_html

    def section_text(document: str) -> str:
        record = next(
            (
                item
                for item in _plan_html._structural_spans(document)
                if item.tag == "section" and item.kind == "comments"
            ),
            None,
        )
        return document[record.start : record.end] if record is not None else ""

    def canonical(document: str, *, stamps: bool = True) -> str:
        soup = BeautifulSoup(document, "html.parser")
        if not stamps:
            for element in soup.find_all("meta"):
                if element.get("name") in {"plan-version", "plan-modified"}:
                    element.decompose()
        return _collapse_inter_tag(str(soup))

    original = _plan_html.read_state(before)
    comment_id = f"{RUN_COMMENT_PREFIX}{re.sub(r'[^A-Za-z0-9._-]+', '-', run_id)}"
    if any(
        row.get("id") == comment_id
        for rows in (original.get("comments") or {}).values()
        for row in rows
    ):
        return
    current = path.read_text(encoding="utf-8")
    state = _plan_html.read_state(current)
    expected_comments = {
        key: list(rows) for key, rows in (original.get("comments") or {}).items()
    }
    for key, rows in (state.get("comments") or {}).items():
        for row in rows:
            if row.get("id") == comment_id:
                expected_comments.setdefault(key, []).append(row)
    if expected_comments == (original.get("comments") or {}):
        return
    expected_state = {
        **original,
        "comments": expected_comments,
        "version": state.get("version"),
        "modified": state.get("modified"),
    }
    if original.get("status") in {"draft", "pending"}:
        expected_state["status"] = "in-progress"
    expected = _plan_html.write_state(
        before, expected_state, drop_authored_impl_meta=True
    )
    if canonical(current) == canonical(expected):
        restored = before
    else:
        current_section = section_text(current)
        if canonical(current_section) == canonical(section_text(expected)):
            replacement = section_text(before)
        else:
            section = BeautifulSoup(current_section, "html.parser")
            for comment in section.select(".r-comment"):
                if comment.get("data-id") == comment_id:
                    comment.decompose()
            replacement = str(section)
        restored = _plan_html._splice_section(current, "comments", replacement)
        if canonical(restored, stamps=False) == canonical(before, stamps=False):
            restored = before
    _store.write_atomically(path, lambda handle: handle.write(restored))


def _commit_preserving_plan_text(
    *,
    run_id: str,
    verdict: str,
    checkout: Path,
    targets: Sequence[Path],
    text_edits: Mapping[Path, str],
    subject: str | None,
    body: str | None,
    store_row_written: bool,
) -> dict[str, Any]:
    """Commit a private index projection without writing over the editor's prose."""
    from contextlib import ExitStack

    from reckon.crew.merge import _commit_tree, _run

    subject = subject or f"promote({run_id}): {verdict}"
    body = body or (
        "Record the run and its landing comment while leaving pending authored "
        "prose uncommitted for its editor."
    )
    head = _head_revision(checkout)
    reversals = _staged_reversals(checkout)
    blobs = {}
    retained = {}
    environment = {}

    def private_git(*arguments: str, input: str | None = None):
        result = _run(checkout, *arguments, input=input, env=environment)
        if result.returncode:
            raise CrewError(result.stderr.strip() or result.stdout.strip())
        return result.stdout.strip()

    def require_projection(path: Path) -> str:
        projection = _verified_plan_text_projection(checkout, path)
        if projection is None:
            raise CrewError(f"the recorded text write no longer matches {path}")
        return projection

    with ExitStack() as locks:
        for path in sorted(text_edits):
            locks.enter_context(_store._serialized_path_lock(path, "plans"))
        try:
            projections = {}
            for path in text_edits:
                projections[path] = require_projection(path)
                retained[path] = _worktree_blob(checkout, path)
            with tempfile.TemporaryDirectory(prefix="reckon-landing-index-") as scratch:
                environment = {
                    **os.environ,
                    "GIT_INDEX_FILE": str(Path(scratch) / "index"),
                }

                private_git("read-tree", head)
                for path in targets:
                    relative = path.relative_to(checkout).as_posix()
                    private_git("add", "--", relative)
                    entry = private_git("ls-files", "-s", "--", relative).split()
                    mode, blob = entry[:2]
                    if path in projections:
                        blob = private_git(
                            "hash-object", "-w", "--stdin", input=projections[path]
                        )
                        private_git(
                            "update-index",
                            "--add",
                            "--cacheinfo",
                            f"{mode},{blob},{relative}",
                        )
                    blobs[relative] = (mode, blob)
                tree = private_git("write-tree")
                if tree == private_git("rev-parse", f"{head}^{{tree}}"):
                    return {
                        "committed": False,
                        "reason": "no_change",
                        "landing_check": {
                            "ok": True,
                            "reversals": reversals,
                            "mismatched": [],
                            "pending_prose": [str(path) for path in text_edits],
                        },
                    }
                revision = _commit_tree(
                    checkout, tree, [head], f"{subject}\n\n{body}\n"
                )
                _git(checkout, "update-ref", "HEAD", revision, head)
        except Exception as exc:
            rollback = _restore_landing_writes(
                checkout,
                [path for path in targets if path not in text_edits],
                on_stale_removed=_landing_record_stale_removal(run_id),
            )
            for path, before in text_edits.items():
                _remove_text_landing_comment(path, before, run_id)
                rollback[str(path)] = True
            if store_row_written:
                _discard_run_store_row(run_id)
            _record_landing_refusal(
                run_id,
                step="text-commit",
                message=str(exc),
                checkout=checkout,
                rollback=rollback,
            )
            raise _landing_refusal(
                f"could not commit the landing while preserving pending prose: {exc}",
                rollback,
            ) from exc
        entries = "".join(
            f"{mode} {blob}\t{relative}\n" for relative, (mode, blob) in blobs.items()
        )
        updated, _retries = _run_waiting_out_a_held_index_lock(
            checkout,
            lambda _attempt: _run(
                checkout, "update-index", "--index-info", input=entries
            ),
            attempts=_INDEX_LOCK_RETRY_ATTEMPTS,
            retry_seconds=_INDEX_LOCK_RETRY_INTERVAL_SECONDS,
            on_stale_removed=_landing_record_stale_removal(run_id),
        )
        mismatched = [
            row
            for row in _landing_path_mismatches(checkout, targets)
            if not (
                checkout / row["path"] in text_edits
                and row["head"] == row["index"] == blobs[row["path"]][1]
                and row["worktree"] == retained[checkout / row["path"]]
            )
        ]
        check = {
            "ok": updated.returncode == 0 and not mismatched,
            "reversals": reversals,
            "mismatched": mismatched,
            "pending_prose": [str(path) for path in text_edits],
        }
        _append_landing_record(
            run_id,
            {
                "time": _utc_now(),
                "step": "commit",
                "committed": True,
                "commit": revision,
                "head_before": head,
                "landing_check": check,
            },
        )
        return {
            "committed": True,
            "subject": subject,
            "paths": [str(path) for path in targets],
            "landing_check": check,
        }


def _commit_landing_writes(
    *,
    run_id: str,
    verdict: str,
    checkout: Path,
    paths: Sequence[Path],
    subject: str | None = None,
    body: str | None = None,
    store_row_written: bool = False,
    plan_text_edits: Mapping[Path, str] | None = None,
    expected_contents: Mapping[Path, bytes] | None = None,
) -> dict[str, Any]:
    """Commit available landing writes under the lazy branch lease."""
    if not any(Path(path).is_file() for path in paths):
        return {"committed": False, "reason": "no_write"}
    with _branch_write_scope():
        _acquire_branch_write(checkout)
        try:
            return _commit_branch_writes(
                run_id=run_id,
                verdict=verdict,
                checkout=checkout,
                paths=paths,
                subject=subject,
                body=body,
                store_row_written=store_row_written,
                plan_text_edits=plan_text_edits,
                expected_contents=expected_contents,
            )
        finally:
            _release_branch_write()


def _commit_branch_writes(
    *,
    run_id: str,
    verdict: str,
    checkout: Path,
    paths: Sequence[Path],
    subject: str | None = None,
    body: str | None = None,
    store_row_written: bool = False,
    plan_text_edits: Mapping[Path, str] | None = None,
    expected_contents: Mapping[Path, bytes] | None = None,
) -> dict[str, Any]:
    """Commit promotion's own store writes in one landing commit.

    Stages exactly the given paths (never a whole-tree add) and commits only
    those paths under a subject naming the promoted run and its gate verdict.
    Other changes already staged in the shared index remain staged. A landing
    leaves the checkout with no uncommitted change at the paths promotion
    wrote. A write that cannot be staged or committed attempts to restore
    those paths and refuses. A blocked restore preserves paths held by HEAD;
    callers that already appended a ledger row must report that append.

    ``store_row_written`` states that this attempt's own append inserted the
    run's row in the rebuildable store. A refused landing then removes it,
    because the store indexes a committed ledger and this run's row did not
    commit: the retry must be able to insert it rather than collide with it.
    An append that only found the row already present leaves it alone.

    ``subject`` and ``body`` override the promotion-flavoured defaults; a
    caller that records a landing that is not a promotion (a gate re-run at
    the integrated revision, a release outcome) passes its own subject naming
    what it did.

    Staging waits out a briefly held index lock: a ``git add`` that fails while
    the checkout holds its ``index.lock`` is retried for a bounded number of
    attempts and each retry is recorded, so a lock a peer releases in seconds no
    longer turns a completed promotion into a failed verb. The commit and the
    rollback a failed commit runs share that bound: a lock that frees while the
    commit is retrying lets the landing commit, and one that frees while the
    rollback is retrying lets the rollback unstage the forward writes, so a
    briefly held lock no longer leaves a half-landed plan staged in the shared
    index.

    Two checks bracket the commit. Before staging, the shared index is read for
    paths already staged in reverse of an earlier landing; they are reported
    and never repaired, because restoring them would write to an index other
    sessions share. After the commit returns, each written path's blobs in
    HEAD, the index and the working tree are read once and any disagreement is
    reported; nothing is rolled back, because the commit has landed. Every
    refusal appends its step, git's message, the HEAD the rollback read and the
    rollback's per-path report to the run's record, and a success appends its
    commit, the HEAD before it and its landing check.
    """
    targets = sorted(
        {Path(p).expanduser().resolve() for p in paths if Path(p).is_file()}
    )
    if not targets:
        return {"committed": False, "reason": "no_write"}
    pending_text = {
        path: text for path, text in (plan_text_edits or {}).items() if path in targets
    }
    if pending_text:
        return _commit_preserving_plan_text(
            run_id=run_id,
            verdict=verdict,
            checkout=checkout,
            targets=targets,
            text_edits=pending_text,
            subject=subject,
            body=body,
            store_row_written=store_row_written,
        )
    reversals = _staged_reversals(checkout)
    staged = _stage_landing_writes(run_id, checkout, targets)
    if staged.returncode != 0:
        lock_note = _index_lock_outlasted_bound_note(
            checkout,
            attempts=_INDEX_LOCK_RETRY_ATTEMPTS,
            retry_seconds=_INDEX_LOCK_RETRY_INTERVAL_SECONDS,
        )
        head = _head_revision(checkout)
        rollback = _restore_landing_writes(
            checkout,
            targets,
            on_stale_removed=_landing_record_stale_removal(run_id),
            expected_contents=expected_contents,
        )
        if store_row_written:
            _discard_run_store_row(run_id)
        _record_landing_refusal(
            run_id,
            step="stage",
            message=staged.stderr.strip() or staged.stdout.strip(),
            checkout=checkout,
            rollback=rollback,
            head=head,
        )
        raise _landing_refusal(
            f"could not stage the landing writes for run {run_id!r} in "
            f"{checkout}: {staged.stderr.strip() or staged.stdout.strip()}"
            f"{lock_note}"
            f"{_unrestored_landing_writes(rollback)}",
            rollback,
        )
    subject = subject or f"promote({run_id}): {verdict}"
    body = body or (
        "Record the landing: append the run to the project ledger and its "
        "plan comment in one commit, so a promotion leaves the checkout "
        "without uncommitted state at the paths it wrote."
    )
    unchanged = _git(
        checkout,
        "diff",
        "--cached",
        "--quiet",
        "--",
        *(str(p) for p in targets),
        check=False,
    )
    if unchanged.returncode == 0:
        return {
            "committed": False,
            "reason": "no_change",
            "landing_check": {
                "ok": True,
                "reversals": reversals,
                "mismatched": [],
            },
        }
    head_before = _head_revision(checkout)

    def record_commit_retry(attempt: int, result: subprocess.CompletedProcess) -> None:
        _append_landing_record(
            run_id,
            {
                "time": _utc_now(),
                "step": "commit_retry",
                "attempt": attempt,
                "message": result.stderr.strip() or result.stdout.strip(),
            },
        )

    def commit_by_pathspec() -> subprocess.CompletedProcess:
        return _git(
            checkout,
            "commit",
            "--only",
            "-m",
            subject,
            "-m",
            body,
            "--",
            *(str(p) for p in targets),
            check=False,
        )

    def commit_staged_writes(_attempt: int) -> subprocess.CompletedProcess:
        # While an earlier attempt waited on a peer's index lock, that peer's
        # index write can have dropped a path this landing added, and a commit
        # by pathspec refuses a path the index no longer knows. Such a refusal
        # stages the paths again and commits once more.
        result = commit_by_pathspec()
        if result.returncode != 0 and "did not match any file" in result.stderr:
            restaged = _git(
                checkout, "add", "--", *(str(p) for p in targets), check=False
            )
            if restaged.returncode != 0:
                return restaged
            result = commit_by_pathspec()
        return result

    committed, _retries = _run_waiting_out_a_held_index_lock(
        checkout,
        commit_staged_writes,
        attempts=_INDEX_LOCK_RETRY_ATTEMPTS,
        retry_seconds=_INDEX_LOCK_RETRY_INTERVAL_SECONDS,
        on_retry=record_commit_retry,
        on_stale_removed=_landing_record_stale_removal(run_id),
    )
    if committed.returncode != 0:
        lock_note = _index_lock_outlasted_bound_note(
            checkout,
            attempts=_INDEX_LOCK_RETRY_ATTEMPTS,
            retry_seconds=_INDEX_LOCK_RETRY_INTERVAL_SECONDS,
        )
        head = _head_revision(checkout)
        rollback = _restore_landing_writes(
            checkout,
            targets,
            on_stale_removed=_landing_record_stale_removal(run_id),
            expected_contents=expected_contents,
        )
        if store_row_written:
            _discard_run_store_row(run_id)
        _record_landing_refusal(
            run_id,
            step="commit",
            message=committed.stderr.strip() or committed.stdout.strip(),
            checkout=checkout,
            rollback=rollback,
            head=head,
        )
        raise _landing_refusal(
            f"could not commit the landing writes for run {run_id!r} in "
            f"{checkout}: {committed.stderr.strip() or committed.stdout.strip()}"
            f"{lock_note}"
            f"{_unrestored_landing_writes(rollback)}",
            rollback,
        )
    landing_commit = _head_revision(checkout)
    # A landing moves paths, and the shared index is written by every session in
    # the checkout: what the commit moved is read back once it has landed, and a
    # copy staged with other than HEAD's content is cleared rather than left for
    # the next plain commit to take.
    unstaged = clear_stale_landed_copies(
        checkout, landed_paths(checkout, f"{landing_commit}^", landing_commit)
    )
    mismatched = _landing_path_mismatches(checkout, targets)
    landing_check = {
        "ok": not mismatched,
        "reversals": reversals,
        "mismatched": mismatched,
        "unstaged": unstaged,
    }
    _append_landing_record(
        run_id,
        {
            "time": _utc_now(),
            "step": "commit",
            "committed": True,
            "commit": landing_commit,
            "head_before": head_before,
            "landing_check": landing_check,
        },
    )
    return {
        "committed": True,
        "subject": subject,
        "paths": [str(p) for p in targets],
        "landing_check": landing_check,
    }


def _revision_is_ancestor(checkout: Path, revision: str, target: str) -> bool:
    """Report whether ``revision`` is an ancestor of ``target`` in ``checkout``.

    A git failure here is an instrument fault, not a verdict: reporting it as
    "not an ancestor" would turn a broken probe into a finding about a run.
    """
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", revision, target],
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise CrewError(
        f"git could not compare {revision} against {target} in {checkout}: "
        f"{result.stderr.strip() or result.stdout.strip() or result.returncode}"
    )


from reckon.crew.merge import (
    _blob_id,
    _git_dir,
    _index_lock_age_seconds,
    _index_lock_held,
    _run_waiting_out_a_held_index_lock,
    clear_stale_landed_copies,
    landed_paths,
    note_stale_index_lock_removal,
    stale_index_lock_removal_line,
)
from reckon.crew.promotion_evidence import (
    _COMMITLESS_ROLES,
    _commit_canonical_id,
    _commitless_changed_paths_declares_absence,
    _commits_field_declares_absence,
    _declares_absent_commits,
    _foreign_repository,
    _worktree_git_paths,
    _worktree_repository_changes,
)
from reckon.crew.promotion_release import (
    _record_worktree,
)
