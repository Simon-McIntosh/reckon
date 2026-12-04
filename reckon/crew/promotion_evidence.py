from __future__ import annotations

# Imports below the definitions resolve sibling cycles after names are bound.
# ruff: noqa: E402
import hashlib
import json
import os
import re
import subprocess
import threading
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from reckon import (
    _store,
)
from reckon import (
    ledger as ledger_module,
)
from reckon.crew import review as review_module
from reckon.crew.node import (
    CrewError,
    role_may_write_repository_paths,
)
from reckon.crew.recovery import _resolve_commit
from reckon.crew.reports import (
    _NONE_VALUES as _MANIFEST_NOTHING,
)
from reckon.crew.reports import (
    _terminal_exit_status,
    parse_manifest,
)
from reckon.crew.runs import (
    _manifest_freshness,
    drain,  # noqa: F401 - importable so a caller can substitute the fleet reading's drain
    run_dir,
)

_COORDINATOR_LANDING_AUTHOR = "reckon-build"


_WORKER_RECORD_NAME = "worker.json"


_ATTEMPT_RECORD_NAME = "attempt.json"


def scoped_diff_stat(
    *,
    cwd: str | Path,
    base: str,
    head: str = "HEAD",
    paths: Iterable[str] = (),
) -> dict[str, Any]:
    """Count the lines a run changed inside its own write scope.

    Measured against the node's exclusive paths rather than the whole diff, so
    the number describes the node rather than whatever else the branch carried.
    An unmeasurable diff is an explicit absence. Command diagnostics are not
    measurements and must never enter the durable numeric field.
    """
    if not base:
        return {"available": False, "reason": "missing_base"}
    for revision in (base, head):
        if not _resolve_commit(Path(cwd), revision):
            return {"available": False, "reason": "unresolvable_revision"}
    argv = ["git", "diff", "--numstat", f"{base}..{head}"]
    if paths:
        argv += ["--", *[str(path) for path in paths]]
    result = subprocess.run(
        argv, cwd=str(cwd), capture_output=True, text=True, check=False
    )
    if result.returncode:
        return {"available": False, "reason": "diff_unavailable"}
    added = removed = files = 0
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        files += 1
        # A binary file reports "-" for both counts; it changed, but no lines did.
        added += int(parts[0]) if parts[0].isdigit() else 0
        removed += int(parts[1]) if parts[1].isdigit() else 0
    return {"added": added, "removed": removed, "files": files}


@dataclass(frozen=True)
class _CumulativeDiff:
    paths: tuple[str, ...]
    changed_lines: dict[str, Any]


def _merge_repair_scope(
    record: Mapping[str, Any], *, tree: Path, head: str
) -> _CumulativeDiff | None:
    """Measure a repaired head from its common ancestor with primary.

    Only a run that merged primary beyond its dispatch base takes this path.
    Other runs retain the cited-commit measurement, including its accounting
    for paths rewritten across commits. Once primary already contains the head,
    the citations remain the evidence of what the run delivered.
    """
    from reckon.crew import merge

    base = str(record.get("base_sha") or "").strip()
    repository = str(record.get("repo") or "").strip()
    if not base or not repository or tree.resolve() == Path(repository).resolve():
        return None
    primary = merge._run(Path(repository), "rev-parse", "HEAD")
    if primary.returncode:
        raise CrewError("cannot read primary for merge-repaired run scope")
    common = merge._run(tree, "merge-base", primary.stdout.strip(), head)
    if common.returncode or not common.stdout.strip():
        raise CrewError("cannot read the merge-repaired run's common ancestor")
    common_base = common.stdout.strip()
    if common_base in {head, base}:
        return None
    history = merge._run(
        tree, "rev-list", "--merges", "--first-parent", f"{base}..{head}"
    )
    if history.returncode:
        raise CrewError("cannot read the merge-repaired run's merge history")
    if not history.stdout.strip():
        return None
    try:
        paths = tuple(
            path for _status, path in merge._changed_paths(tree, common_base, head)
        )
    except merge.MergeError as exc:
        raise CrewError(f"cannot measure merge-repaired run scope: {exc}") from exc
    if not paths:
        # A head that delivers nothing relative to primary names no path, and a
        # repaired scope over no path reads zero. That is the zero the
        # cited-commit measurement refuses to record, so this path declines and
        # lets the citations answer: the run's own commits are what it did,
        # whether the merge kept or discarded their content.
        return None
    counts = scoped_diff_stat(cwd=tree, base=common_base, head=head, paths=paths)
    if not counts.get("available", True):
        raise CrewError("cannot measure merge-repaired run line counts")
    return _CumulativeDiff(paths, counts)


# A cited commit list names immutable objects, so the scope its diffs measure
# never changes. The station asks for one finished run's scope on every pass
# that judges whether the run still owes a review, and each answer was a fresh
# git diff, recomputed whenever anything else in the run's cache key moved.
# Only a measured answer over full object names is kept: a symbolic revision
# can move, and an unavailable diff is worth reading again.
_COMMITTED_SCOPES: OrderedDict[tuple[str, tuple[str, ...]], _CumulativeDiff] = (
    OrderedDict()
)
_COMMITTED_SCOPE_LIMIT = 4096
_COMMITTED_SCOPE_LOCK = threading.Lock()
_FULL_OBJECT_NAME = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _committed_scope(
    *, cwd: Path, commits: Sequence[str], run_id: str = ""
) -> _CumulativeDiff:
    """The cited commits' scope, measured once for each list of object names."""
    names = tuple(str(commit) for commit in commits)
    if not names or not all(_FULL_OBJECT_NAME.fullmatch(name) for name in names):
        return _committed_scope_uncached(cwd=cwd, commits=commits, run_id=run_id)
    key = (str(cwd), names)
    with _COMMITTED_SCOPE_LOCK:
        cached = _COMMITTED_SCOPES.get(key)
        if cached is not None:
            _COMMITTED_SCOPES.move_to_end(key)
            return _CumulativeDiff(cached.paths, dict(cached.changed_lines))
    scope = _committed_scope_uncached(cwd=cwd, commits=commits, run_id=run_id)
    if scope.changed_lines.get("available", True):
        with _COMMITTED_SCOPE_LOCK:
            _COMMITTED_SCOPES[key] = _CumulativeDiff(
                scope.paths, dict(scope.changed_lines)
            )
            while len(_COMMITTED_SCOPES) > _COMMITTED_SCOPE_LIMIT:
                _COMMITTED_SCOPES.popitem(last=False)
    return scope


def _committed_scope_uncached(
    *, cwd: Path, commits: Sequence[str], run_id: str = ""
) -> _CumulativeDiff:
    """Return paths and counts from the cited commits' own diffs.

    A tree diff from the first cited commit's parent to the run's tip is a diff
    of a span, not of a run: a head that merged the integration branch carries
    every path that branch changed, and the span charges them to the run. The
    paths are therefore read from each cited commit's diff against its first
    parent, and a cited merge is skipped rather than resolved, because what a
    merge brought in belongs to the branch it came from — not to the run that
    merged it.

    A citation list of merges alone carries no such commit, and a run's work
    can reach the record inside a merge: each cited merge is then measured
    against its first parent, which is the content the merge brought, so the
    run is charged that content rather than recorded as changing nothing.

    The counts are one net diff over the measured commits, restricted to the
    paths those commits touched and headed at the last of them, so a trailing
    merge is not charged the content it resolved to. Adding each commit's own
    numstat counts churn the run netted out for itself — a path rewritten
    across two cited commits contributes both revisions — so the row would
    describe the run's keystrokes rather than its effect.

    A citation list that measures no path is refused rather than recorded as
    zero: a row of zeros reads as a measured run that changed nothing, and a
    citation list whose commits change no path contains no deliverable at all.
    """
    if not commits:
        return _CumulativeDiff((), {"available": False, "reason": "missing_base"})
    merges = set(_merge_revisions(cwd, commits))
    measured = [commit for commit in commits if commit not in merges]
    if not measured:
        # Every cited commit is a merge, so the run's content is what each
        # merge brought relative to its first parent: that is what gets
        # charged. _merge_revisions preserves citation order.
        measured = [commit for commit in commits if commit in merges]
    paths: list[str] = []
    seen: set[str] = set()
    for commit in measured:
        result = subprocess.run(
            [
                "git",
                "diff",
                "--numstat",
                "--no-renames",
                "-z",
                f"{commit}^1",
                commit,
                "--",
            ],
            cwd=cwd,
            capture_output=True,
            check=False,
        )
        if result.returncode:
            return _CumulativeDiff(
                (), {"available": False, "reason": "diff_unavailable"}
            )
        for raw_line in (item for item in result.stdout.split(b"\0") if item):
            fields = raw_line.split(b"\t", 2)
            if len(fields) != 3:
                continue
            path = os.fsdecode(fields[2])
            if path not in seen:
                seen.add(path)
                paths.append(path)
    if not paths:
        raise CrewError(
            f"run {run_id!r} cites "
            + ", ".join(str(commit) for commit in commits)
            + ", and none of them changes a path, so this citation list "
            "measures no path. Cite the commit(s) whose diff is the work, or "
            "pass --no-commit '<why>' when the run produced none"
        )
    counts = scoped_diff_stat(
        cwd=cwd, base=f"{measured[0]}^1", head=measured[-1], paths=paths
    )
    if not counts.get("available", True):
        return _CumulativeDiff(
            (),
            {"available": False, "reason": counts.get("reason") or "diff_unavailable"},
        )
    return _CumulativeDiff(
        tuple(paths),
        {
            "added": counts["added"],
            "removed": counts["removed"],
            "files": len(paths),
        },
    )


def _scope_paths_at_head(
    record: Mapping[str, Any], *, tree: Path, head: str, paths: Sequence[str]
) -> tuple[str, ...]:
    """Keep cited paths whose change survives between the run's base and head.

    The intersection drops temporary paths and restored content without charging
    paths imported by a merge. Deletions survive the diff too: testing existence
    at the head would silently excuse an undeclared removal. A record with no
    base retains the conservative cited-path union because it cannot establish
    which changes disappeared.
    """
    from reckon.crew import merge

    base = str(record.get("base_sha") or "").strip()
    if not base or not paths:
        return tuple(paths)
    try:
        surviving = set(merge.landed_paths(tree, base, head))
    except merge.MergeError as exc:
        raise CrewError(f"cannot measure scope paths at the run's head: {exc}") from exc
    return tuple(path for path in paths if path in surviving)


def _uncommitted_paths(tree: Path, *, roots: Iterable[Path] | None = None) -> list[str]:
    """Return the tree's own report of the paths it holds uncommitted.

    Untracked paths count: a deliverable written but never staged is exactly
    the work a promotion must not record as landed, so the reading is what the
    working tree holds rather than what the index knows about it. A tree git
    cannot read reports nothing, and the caller treats that as unmeasured
    rather than as clean.

    ``roots`` bounds the read to the repository-relative paths a caller can
    charge a change to, as literal pathspecs. A shared checkout and a fleet
    worktree both carry other sessions' uncommitted work, so an unrestricted
    read walks trees no run declares and then discards what it found; naming
    the roots keeps the walk inside the paths the run answered for. ``None``
    keeps the unrestricted read, which a caller reporting a whole tree needs.
    """
    command = ["git", "status", "--porcelain"]
    if roots is not None:
        pathspecs = [f":(literal){Path(root).as_posix()}" for root in roots]
        if not pathspecs:
            return []
        command += ["--", *pathspecs]
    result = subprocess.run(
        command,
        cwd=tree,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        return []
    paths: list[str] = []
    for line in result.stdout.splitlines():
        entry = line[3:].strip()
        if not entry:
            continue
        if " -> " in entry:
            entry = entry.rsplit(" -> ", 1)[1]
        paths.append(entry.strip('"'))
    return paths


def _declared_repository_roots(
    record: Mapping[str, Any], *, tree: Path
) -> tuple[Path, ...]:
    """Return the paths this run declared it would write or change.

    A promotion may only charge a run with dirt it declared: a shared checkout
    and a fleet worktree both carry other sessions' uncommitted work, so an
    undeclared stray path is not this run's evidence and not this run's
    deliverable. The node's declared write paths and a fresh manifest's changed
    paths are the two declarations a run makes, and a declaration outside the
    repository contributes no root here.

    The node's definition reaches this reader in two shapes: a live pointer
    carries it under ``node`` and a promoted ledger row carries the node id
    there and the definition under ``node_definition``. Both are read, because
    a release audits a row after the pointer is gone and the row's ``node`` is
    the id alone. A reader that assumed the pointer's shape raised on every run
    whose manifest still named changed paths, after the tree had been removed.
    """
    node = record.get("node")
    definition = node if isinstance(node, Mapping) else record.get("node_definition")
    declared = [
        str(path)
        for path in (
            (definition.get("write_paths") or ())
            if isinstance(definition, Mapping)
            else ()
        )
    ]
    manifest_present, fresh = _manifest_freshness(record)
    if manifest_present and fresh:
        try:
            manifest = parse_manifest(
                Path(str(record.get("manifest_path") or "")).read_text(encoding="utf-8")
            )
        except (OSError, KeyError, ValueError):
            manifest = {}
        declared += [
            str(path) for path in _changed_paths_inside_repository(manifest, record)
        ]
    return _repository_scope_paths(
        declared,
        worktree=_scope_worktree(record, tree),
        repository=Path(str(record.get("repo") or tree)),
    )


def _integration_brings_the_run(
    tree: Path, revision: str, run_head: str | None
) -> bool:
    """Report whether ``revision`` is a merge that carries the run's own head.

    A run's work can reach the record inside an integration merge: a
    coordinator merges the run's head, so the merge names the run's head as one
    of its parents. The scope measurement charges that merge the content it
    brought relative to its first parent — the run's work — so the content it
    charges is bounded by what the citation itself carries.

    Being merely descended from the run's head is not enough. A later commit on
    the same branch, or a merge someone else made on top of it, also descends
    from the run's head while bringing content this run never touched, and
    charging its first-parent diff to this run would record another writer's
    work as the run's own. Only the merge that names the run's head as a parent
    is admitted; every other commit outside the run's history stays foreign.
    """
    if not run_head:
        return False
    parents = _commit_parents(tree, revision)
    if len(parents) < 2:
        return False
    return run_head in parents


def _require_commits_beyond_base(
    run_id: str,
    record: Mapping[str, Any],
    commits: Sequence[str],
) -> None:
    """Refuse a promotion whose citations are not work this run made.

    A ledger row asserts what a run produced beyond the base it was dispatched
    against, and two states make that assertion false while still looking true.
    A citation of the base itself, or of any commit behind it, satisfies every
    ancestry question a later sweep asks — so a run reads as landed while
    nothing it did is in the repository, which is the same
    true-statement-for-the-needed-fact shape a promoted revision exists to
    avoid. And a commitless promotion over a tree still holding the run's
    declared work records the run as complete while its deliverable exists in
    no commit at all, which the release step then takes with the worktree.

    The comparison is made in the run's own tree, so a citation that resolves
    to an abbreviated revision still equals the base it names, and a citation
    that resolves nowhere is left to the guard whose refusal names the
    repository it consulted rather than answered here with this one. A tree git
    cannot read, or a base that does not resolve in it, leaves the guard
    silent: an unmeasured citation is not a defect in the citation.

    Reachability is asked about the run's *worktree* head, never the
    repository's. A released worktree is read through the repository that
    shares its object store, and that repository's head follows the integration
    branch: a run whose tree is already gone therefore reads as an unmerged
    branch when measured against it, and the commit the run made was refused
    after the tree it belonged to no longer existed. With no worktree to read,
    the observable question is the one the base answers — the citation is the
    run's work if it descends from the base the run was dispatched against.

    That check measures the run's own worktree and no other tree: a run whose
    worktree directory has been reclaimed holds nothing to measure, and the
    repository is the integration checkout rather than the run's, so its
    operators' untracked files are not this run's uncommitted work.

    Uncommitted declared work is only a defect for a run whose deliverable
    belongs in a commit. A shadow run asserts no code and is refused a
    citation by its own guard, so uncommitted work in its tree is the evidence
    itself: the landing writes it into the run's shadow patch, which is what a
    later reader measures. Refusing its row would leave the comparison arm with
    its evidence in no artifact at all rather than in no commit.

    An integration merge that names the run's own head as one of its parents is
    the run's work too: the merge is the commit that carried it, and the scope
    measurement charges it the content it brought relative to its first parent.
    A commit merely descended from the run's head is not admitted, because what
    it brought is not bounded by what the run did.
    """
    base = str(record.get("base_sha") or "").strip()
    tree = _record_tree(record)
    if not base or tree is None:
        return
    canonical_base = _commit_canonical_id(tree, base)
    if canonical_base is None:
        return
    from reckon.crew.promotion_scope import _declared_manifest_commits
    from reckon.crew.queue_landing import _delivered_revision

    # Only the run's own worktree answers whether a citation is on the run's
    # line. A record whose worktree is gone is read through the repository
    # that shares its object store, whose head follows the integration branch,
    # so a head read there refuses the run's own commit as an unmerged branch.
    canonical_head = (
        _commit_canonical_id(tree, "HEAD")
        if _record_worktree(record) is not None
        else None
    )
    # A run whose reviewed head the lead merged onto the primary branch by hand
    # cites that merge, and a merge commit cannot be on the run's own worktree
    # recording what preceded it: accepting only the run's history would refuse
    # the one commit that is actually the branch. The recording that writes
    # ``recorded_merge`` refused unless the merge carried the run's reviewed
    # head and sat on the local primary branch, so the field names a landing
    # rather than a candidate, and its citation is judged by that recording.
    recorded_merge = str(record.get("recorded_merge") or "").strip()
    canonical_recorded_merge = (
        _commit_canonical_id(tree, recorded_merge) if recorded_merge else None
    )
    # A history-derived presentation must not hide a foreign manifest citation.
    # Reachable merge imports are valid citations but not owned commit records.
    citations = dict.fromkeys(
        [*commits, *_declared_manifest_commits(record)] if commits else ()
    )
    for revision in citations:
        cited = _delivered_revision([str(revision)]) or str(revision).strip()
        if not cited:
            continue
        canonical = _commit_canonical_id(tree, cited)
        if canonical is None:
            continue
        if canonical == canonical_base:
            raise CrewError(
                f"run {run_id!r} cites {canonical} as its own work, but that is "
                f"the base it was dispatched against ({base}). A promotion "
                "records what the run made beyond its base, and a citation of "
                "the base itself would read as landed work that predates the "
                "run. Cite the commit the run committed on top of the base, or "
                "pass --no-commit '<why>' when it produced none"
            )

        carries_the_run = _integration_brings_the_run(tree, canonical, canonical_head)
        if canonical == canonical_recorded_merge:
            # The merge the recording named, which it verified carries this
            # run's head and is on the primary branch; no run history can hold
            # the merge between the run and that branch.
            continue
        predates_base = _revision_is_ancestor(tree, canonical, canonical_base)
        outside_history = (
            canonical_head is not None
            and not carries_the_run
            and not _revision_is_ancestor(tree, canonical, canonical_head)
        )
        if (
            predates_base
            or outside_history
            or (
                canonical_head is None
                and not _revision_is_ancestor(tree, canonical_base, canonical)
            )
        ):
            raise CrewError(
                f"run {run_id!r} cites {canonical}, which is not a commit this "
                f"run made beyond its base {base}: the run's work is what it "
                "committed on its own history, so this citation belongs to "
                "an unmerged branch or predates the run. Cite the run's own commit, "
                "or pass --no-commit '<why>' when it produced none"
            )
    if commits:
        return
    if _is_shadow(record):
        # A shadow's deliverable is its retained patch, not a commit, so its
        # tree holding uncommitted work is the shadow's normal state rather
        # than work the release step would take with the worktree: the
        # landing writes the patch before the tree is released, which is where
        # a shadow's work is kept.
        return
    # The dirt this refuses is the run's own, and the only tree that can hold
    # the run's own work is the worktree it worked in. Once that directory is
    # gone there is nothing left to measure, and the repository sharing its
    # object store is a different tree — the integration checkout, carrying
    # whatever its own operators keep uncommitted. Reading it in the missing
    # worktree's place charges the lead's untracked files to a run that never
    # touched them, so a gone worktree ends the check as no evidence rather
    # than as evidence of dirt. A worktree that still exists is read as before.
    worktree = _record_worktree(record)
    if worktree is None:
        return
    roots = _declared_repository_roots(record, tree=worktree)
    if not roots:
        return
    uncommitted = _uncommitted_paths(worktree, roots=roots)
    if not uncommitted:
        return
    held = [
        path
        for path in uncommitted
        if any(Path(path) == root or Path(path).is_relative_to(root) for root in roots)
    ]
    if not held:
        return
    raise CrewError(
        f"run {run_id!r} cites no commit beyond its base {base} while its "
        "worktree holds its own declared work uncommitted: "
        + ", ".join(sorted(held))
        + ". Promoting it would record the run as landed with that work in no "
        "commit, and the release step takes the worktree with it. Commit the "
        "work and cite the commit, so the row points at something the run made"
    )


def _registered_repository_roots() -> list[Path]:
    """Return the repository root of every registered project mount."""
    path = _store._mounts_path()
    if not path.exists():
        return []
    try:
        mounts = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    roots: list[Path] = []
    for raw in (mounts or {}).values():
        try:
            docs = Path(str(raw)).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        root = docs.parent
        if root not in roots and (root / ".git").exists():
            roots.append(root)
    return roots


def _run_commit_directory(record: Mapping[str, Any]) -> Path | None:
    """The directory a run's commit objects are read through, or None.

    A run commits in its own worktree, and a worktree is a checkout of a
    repository that shares its object store, so the same revisions resolve
    through the repository as well. The worktree is released once the run ends,
    and the path it named is then not a directory at all: a git call whose
    working directory has been removed raises rather than reporting, which left
    a run whose worktree was already reclaimed impossible to promote. Reading
    its commits through the repository instead keeps resolution, ancestry and
    citation checks answering for it as they did while the worktree was there.
    A record that names no readable directory names none at all: an empty field
    is absent rather than the current directory, and a caller reads the absence
    as a citation that cannot be measured rather than one that is absent.
    """
    return _record_tree(record)


def _commit_canonical_id(root: Path, revision: str) -> str | None:
    """Return the canonical object id one revision names, or None.

    The same resolution the scope paths use, returning the canonical id rather
    than a boolean so an abbreviated or branch-named revision can be compared
    against another spelling of the same commit. None is an unresolvable
    revision, never evidence of absence. A root that is not a readable
    directory is unmeasurable in the same way — a git invocation whose working
    directory has been removed raises rather than reporting — and a caller
    holding a run's record reads through ``_run_commit_directory`` so a
    released worktree is never the directory this call runs in.
    """
    if not root.is_dir():
        return None
    return _resolve_commit(root, revision) or None


def _entry_commit_ids(root: Path, entry: str) -> list[str]:
    """The commits one citation entry names, read by the entry reader.

    A presented entry is a manifest entry, so a citation is the ids it carries:
    a bare id, an id followed by the subject it was committed under, several
    ids separated by spaces or commas, and a ``commit: <id>`` list item all
    name what their ids name. The grammar has one home in ``promotion_scope``,
    which reads it beside the manifest field, and asking it here keeps a
    promotion's presentation from refusing a form the ledger accepts.
    """
    from reckon.crew.promotion_scope import _entry_commits

    return _entry_commits(root, entry)


def _entry_names_a_commit(root: Path, entry: str) -> bool:
    """Whether one citation entry names at least one commit in the store."""
    return bool(_entry_commit_ids(root, entry))


def _commit_resolves_in(root: Path, revision: str) -> bool:
    """Report whether one revision names a commit object in one repository."""
    return _commit_canonical_id(root, revision) is not None


def _declares_absent_commits(entry: str) -> bool:
    """Whether one ``commits:`` entry declares absence rather than citing an
    id.

    A report-only node writes ``commits: none (repository worktree remained
    clean)``: the record stating it has no commit to cite, not a citation that
    fails to resolve. Read as the declaration it is, so no store is asked about
    it, and a manifest that names no commit is unaffected by the citation check.
    The vocabulary itself is reports' — one statement of what an explicit
    nothing looks like in a manifest field — so a word added there is honoured
    here rather than shadowed by a second list.
    """
    head = entry.split("(", 1)[0].strip().lower()
    return head in _MANIFEST_NOTHING


_COMMITLESS_ROLES: frozenset[str] = frozenset({"review", "investigate"})


_ABSENCE_BOUNDARY = r"(?!\w)"


_FIELD_LINE = re.compile(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$")


def _raw_manifest_field(text: str, key: str) -> str | None:
    """The value one ``key: value`` field carries, as the node wrote it.

    The parsed manifest cannot answer this question. Its list reader empties a
    field that holds only an absence word, so ``commits: none, no repository
    change`` loses the word ``none`` and arrives as ``['no repository change']``
    — the declaration gone before anything reads it. What the node wrote is the
    text, so the raw line's value is returned here instead. A JSON manifest
    shares no such line and returns ``None``; the caller then falls back to the
    parsed entries, which is all a JSON field ever offered.
    """
    if text.lstrip().startswith(("{", "[")):
        return None
    for line in text.splitlines():
        match = _FIELD_LINE.match(line)
        if match and match.group(1).lower() == key.lower():
            return match.group(2)
    return None


def _opens_with_an_absence_word(value: str) -> bool:
    """Whether a raw field value opens with an absence word and then a boundary.

    The word must stand alone — followed by the end of the value or by any
    character that is not a letter, digit or underscore, so sentence punctuation
    such as a full stop, an en dash, a slash or a closing parenthesis ends the
    word exactly as the end of the value does. ``nonesuch`` begins with the
    letters of ``none`` but continues with a letter, so it is a different word,
    not a declaration, and is read as the citation it looks like.
    """
    stripped = value.strip()
    return any(
        re.match(rf"{re.escape(word)}{_ABSENCE_BOUNDARY}", stripped, re.IGNORECASE)
        for word in _MANIFEST_NOTHING
        if word
    )


def _commitless_changed_paths_declares_absence(
    manifest_text: str, record: Mapping[str, Any]
) -> bool:
    """Whether a commitless run's ``changed_paths`` field claims no change.

    The plain declaration reader, on the same boundary the ``commits`` field
    uses. A value in this field may itself be a path — ``none.txt`` is a
    filename as plausibly as ``none`` is a declaration — so any narrower shape
    rule could only guess which one a value meant, and each guess was answered
    by the next prose shape that spoofed it. The claim is read here and it is
    not evidence: whether the claim holds is settled from the worktree, by
    ``_worktree_repository_changes``.
    """
    raw = _commitless_raw_field(manifest_text, record, "changed_paths")
    return raw is not None and _opens_with_an_absence_word(raw)


def _worktree_git_paths(tree: Path, *arguments: str) -> tuple[str, ...] | None:
    """The path lines one ``git`` call prints in the run's worktree.

    ``None`` when the call cannot be made or fails, which the caller reads as
    "nothing measurable here" rather than as "no change": a run whose worktree
    cannot be read is not evidence of a clean one.
    """
    if not tree.is_dir():
        return None
    completed = subprocess.run(
        ["git", *arguments],
        cwd=tree,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode:
        return None
    return tuple(line for line in completed.stdout.splitlines() if line.strip())


_PROVISIONED_WORKTREE_ENTRIES: frozenset[str] = frozenset({".venv"})


def _worktree_repository_changes(record: Mapping[str, Any]) -> tuple[str, ...]:
    """The repository paths a run's worktree changed against its base sha.

    The path-based declaration rules are gone because no shape rule can tell a
    path from a declaration in a free-text field: ``none.txt`` is a filename and
    ``none, no repository change`` opens with the word ``none``, and every
    attempt to separate them was answered by the next prose shape that spoofed
    it. So a commitless role's claim to have changed nothing is checked against
    the worktree itself, which cannot be written to or spoofed by the manifest.
    Three measurements, taken in the run's own worktree, are unioned:

    * the files the worktree's commits touched between the run's recorded
      ``base_sha`` and its ``HEAD``,
    * the tracked files it has modified, staged or not,
    * the untracked repository files it holds, read through
      ``_worktree_untracked_paths`` so the exemption and this check share one
      enumeration rather than two git verbs that can drift.

    An empty result is the only condition under which a commitless role may
    promote with no commits. A run that records no base sha or no readable
    worktree yields the empty tuple, so an unmeasurable run falls through to the
    manifest check rather than being refused on no evidence — the same silence
    ``_require_gate_evidence`` keeps when it cannot read the repository.
    """
    # The worktree is the only tree this measures: the record's repository is a
    # different tree the run did not work in, so a change found there is not
    # this run's, and a blank field names no tree rather than the current
    # directory.
    tree = _record_worktree(record)
    if tree is None:
        return ()
    base = str(record.get("base_sha") or "").strip()
    changed: set[str] = set()
    if base:
        committed = _worktree_git_paths(tree, "diff", "--name-only", base, "HEAD")
        if committed:
            changed.update(committed)
    modified = _worktree_git_paths(tree, "diff", "--name-only")
    if modified:
        changed.update(modified)
    changed.update(_worktree_untracked_paths(tree))
    return tuple(sorted(changed))


def _manifest_declares_no_change(
    record: Mapping[str, Any], manifest: Mapping[str, Any], manifest_text: str
) -> bool:
    """Whether a run's manifest declares no repository work against its base.

    The manifest half of the unchanged-run exemption. A fresh manifest whose
    ``changed_paths`` claims no repository path and which cites no commit other
    than the base the run was dispatched against has declared that it changed
    nothing. Like every other declaration this is read, not believed: whether
    the claim holds is settled from the worktree by
    ``_worktree_unchanged_since_base``.
    """
    if not _changed_paths_declare_no_paths(manifest, record, manifest_text):
        return False
    base = str(record.get("base_sha") or "").strip()
    # The run's own worktree only: the repository is a different tree whose
    # history this run did not write, and a blank field names no tree rather
    # than the current directory. With no tree named, a citation is not settled
    # here at all.
    tree = _record_worktree(record)
    if tree is None:
        return False
    canonical_base = _commit_canonical_id(tree, base) if base else None
    for raw in manifest.get("commits") or ():
        cited = str(raw).strip()
        if not cited:
            continue
        canonical = _commit_canonical_id(tree, cited)
        if canonical is None or canonical_base is None or canonical != canonical_base:
            return False
    return True


def _worktree_untracked_paths(tree: Path) -> tuple[str, ...]:
    """The untracked repository paths a worktree holds, minus provisioned ones.

    The single reader of a worktree's untracked paths: both the unchanged-run
    exemption and the commitless change check take their untracked set from
    here, so the two cannot read the same fact through two git verbs that
    drift. Read from ``git ls-files --others --exclude-standard`` so an
    untracked deliverable is visible at file precision — an untracked file is
    exactly the repository work a commitless run can leave behind while its
    ``HEAD`` still sits on the base. The provisioned ``.venv`` symlink the
    dispatch rule plants in every worktree is not the run's work and is
    dropped.
    """
    listed = _worktree_git_paths(tree, "ls-files", "--others", "--exclude-standard")
    if not listed:
        # A worktree whose directory is gone yields ``None`` rather than an empty
        # list, and the honest reading of an unmeasurable tree is the empty set:
        # a commitless run whose tree has been reclaimed holds no untracked path
        # this check can see, so it reads as no repository change rather than
        # raising on the iteration.
        return ()
    untracked: list[str] = []
    for line in listed:
        path = line.strip().strip('"')
        if not path:
            continue
        if Path(path).parts and Path(path).parts[0] in _PROVISIONED_WORKTREE_ENTRIES:
            continue
        untracked.append(path)
    return tuple(untracked)


def _worktree_unchanged_since_base(record: Mapping[str, Any]) -> bool:
    """Whether the run's worktree still sits on its base with no change.

    The worktree half of the unchanged-run exemption, and the only measurement
    of it: the manifest cannot be written to or spoofed by the worktree. The
    exemption is a claim about a worktree that is still there to be measured,
    so a run whose worktree directory is gone is proved nothing and the suite
    pair is required as before. A worktree that exists must have its ``HEAD``
    equal to the recorded base, no tracked file modified against it staged or
    not, and no untracked path the run left behind beside the provisioned
    symlink — an unstaged deliverable is repository work even when ``HEAD``
    never moved. A run that records no base cannot be proved unchanged against
    one, so an existing worktree with no base is refused the exemption rather
    than allowed on its manifest alone.
    """
    tree = _record_worktree(record)
    if tree is None:
        return False
    base = str(record.get("base_sha") or "").strip()
    if not base:
        return False
    canonical_base = _commit_canonical_id(tree, base)
    head = _worktree_git_paths(tree, "rev-parse", "HEAD")
    if canonical_base is None or not head:
        return False
    if _commit_canonical_id(tree, head[0]) != canonical_base:
        return False
    if _worktree_git_paths(tree, "diff", "--name-only", "HEAD"):
        return False
    return not _worktree_untracked_paths(tree)


def _run_changed_nothing(record: Mapping[str, Any]) -> bool:
    """Whether an armed run's own manifest and worktree show no change.

    The single condition under which an armed promotion may carry a suite delta
    of ``unchanged`` with no baseline and after suite pair: a fresh manifest
    declaring no changed path and no commit beyond the base, beside a worktree
    still sitting on that base. A run whose worktree head moved past the base,
    or whose manifest names a changed path or a commit past the base, is not
    this case and is refused as before.
    """
    manifest_present, fresh = _manifest_freshness(record)
    if not (manifest_present and fresh):
        return False
    if not _worktree_unchanged_since_base(record):
        return False
    manifest_text = _manifest_text(record)
    try:
        manifest = parse_manifest(manifest_text)
    except (OSError, KeyError, ValueError):
        return False
    return _manifest_declares_no_change(record, manifest, manifest_text)


def _commitless_raw_field(
    manifest_text: str, record: Mapping[str, Any], key: str
) -> str | None:
    """One field's raw value when a commitless role wrote the manifest.

    A report-only node writes one sentence into a field — ``commits: none
    (review node, no repository change)``, ``changed_paths: none under the
    repository; the sole deliverable is the report``. The list reader splits the
    field on commas and empties a field holding only an absence word, so once
    parsed neither shape still opens with the declaration: the first arrives as
    ``['none (review node', 'no repository change)']`` and the second as
    ``['no repository change']``. Read entry by entry, the surviving tail looks
    like an unresolvable citation and the line has to be blanked by hand — the
    symptom the raw-field reading removes.

    The value is returned only for a role that carries no repository work. A
    role that commits keeps the existing entry-by-entry reading, so a field
    opening with ``none`` beside further text is still resolved and still refused
    when that text names nothing.
    """
    from reckon.crew.recovery import _pointer_role

    if _pointer_role(record) not in _COMMITLESS_ROLES:
        return None
    return _raw_manifest_field(manifest_text, key)


def _commits_field_declares_absence(
    manifest_text: str, record: Mapping[str, Any]
) -> bool:
    """Whether a commitless run's ``commits`` field declares an absence.

    The ``commits`` field follows the permissive boundary — the absence word
    ending at the value edge or at any character that is not a letter, digit or
    underscore. It is safe here because a commit value cannot be a path: a
    revision citation either is the declared absence or names a commit, so
    reading ``none`` before a full stop as the declaration costs nothing, and
    the shapes a node actually writes (``none.``, ``none (review node)``,
    ``none under the repository``) all have to be caught.
    """
    raw = _commitless_raw_field(manifest_text, record, "commits")
    if raw is None:
        return False
    if _opens_with_an_absence_word(raw):
        return True
    # A block or JSON list has no declaration at the raw field's head. Each
    # parsed item must declare absence, so a real citation beside one is still
    # resolved and cannot disappear behind the declaration.
    entries = parse_manifest(manifest_text).get("commits") or []
    return bool(entries) and all(_opens_with_an_absence_word(item) for item in entries)


def _manifest_text(record: Mapping[str, Any]) -> str:
    """The run's manifest bytes, or the empty string when it cannot be read."""
    from reckon.crew.runs import resolve_run_path

    try:
        return resolve_run_path(str(record["manifest_path"])).read_text(
            encoding="utf-8"
        )
    except (OSError, KeyError):
        return ""


def _presented_commits_without_a_declaration(
    record: Mapping[str, Any], commits: Iterable[str]
) -> tuple[str, ...]:
    """The commits a promotion presents, with a commitless declaration read as none.

    A review that has no repository work to commit writes the declaration into
    its manifest's ``commits`` field, and the list reader leaves the sentence
    behind where a citation list would be. The declaration parser is the one
    authority on whether that field declares an absence, so it is asked here,
    and a word that only begins with an absence word is not a declaration, so
    such a value is still presented as the citation attempt it looks like.
    """
    presented = tuple(str(sha).strip() for sha in commits if str(sha).strip())
    if presented and _commits_field_declares_absence(_manifest_text(record), record):
        return ()
    return presented


def _unresolved_citations(root: Path, entries: Iterable[str]) -> list[str]:
    """The cited identifiers that resolve to no object in the given store.

    Every identifier a record cites is resolved against the store that owns it,
    and the check asks the store about the value as cited rather than judging
    its spelling. A width or character-class requirement is the trap here:
    measured 2026-09-04 in this repository, a forty-character requirement on a
    sha caused a confabulation and then concealed it, because the producer's
    tooling does not hand it forty characters, so compliance meant guessing. A
    fabricated value passes every shape check — forty hexadecimal characters,
    the right prefix, nothing behind it — and only the store can tell the
    difference.
    """
    return [
        entry
        for entry in entries
        if not _declares_absent_commits(entry) and not _commit_resolves_in(root, entry)
    ]


def _foreign_repository(revision: str, *, exclude: Path) -> Path | None:
    """Name the registered repository a stray revision actually belongs to."""
    for root in _registered_repository_roots():
        if root == exclude:
            continue
        try:
            if _commit_resolves_in(root, revision):
                return root
        except OSError:
            continue
    return None


def _commits_a_presentation_covers(
    tree: Path,
    base: str,
    presented: Iterable[str],
) -> set[str]:
    """The commits one presentation speaks for.

    A presentation names the tip of the run's work, not every commit in it: a
    coordinator who has read the log cites the head, and the commits beneath it
    are the run's own work too because each of them is in ``base..head``. So a
    presented commit covers itself and every commit reachable from it but not
    from the base, and a manifest commit is only short when no presented commit
    covers it. Reading the presentation as an exact list instead reported a
    shortfall against a complete delivery whose head had been cited.

    A base that does not resolve, or a range git cannot enumerate is an
    unmeasured citation rather than a short one: an unmeasured range leaves the
    commit covering only itself, which never claims coverage the repository did
    not confirm.
    """
    covered = set(presented)
    canonical_base = _commit_canonical_id(tree, base) if base else None
    if canonical_base is None:
        return covered
    for commit in sorted(covered):
        result = subprocess.run(
            ["git", "rev-list", f"{canonical_base}..{commit}"],
            cwd=tree,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            continue
        covered.update(
            line.strip() for line in result.stdout.splitlines() if line.strip()
        )
    return covered


def _unresolved_presentation_refusal(
    run_id: str, tree: Path, unresolved: Sequence[str]
) -> CrewError:
    """The one refusal a presentation naming no object is reported with."""
    return CrewError(
        f"run {run_id!r} presents "
        + ", ".join(repr(entry) for entry in unresolved)
        + " as a commit, but that identifier does not resolve to a "
        f"commit object in the run repository ({tree}). The presented "
        "list is what the boundary check and the ledger resolve, so a "
        "value that names nothing is not evidence and is reported "
        "rather than dropped from the comparison. Cite the commit the "
        "run actually wrote, or leave the value out of the presentation"
    )


def _unresolved_declaration_refusal(
    run_id: str, tree: Path, unresolved: Sequence[str]
) -> CrewError:
    """The refusal a manifest citation that names no object is reported with.

    One builder for both promotions: a declared citation is measured whether or
    not the promotion presents commits, so a value that resolves nowhere is
    never dropped from the comparison on the presentation branch and refused on
    the other.
    """
    return CrewError(
        f"run {run_id!r} cites "
        + ", ".join(repr(entry) for entry in unresolved)
        + " as a commit, but that identifier does not resolve to a commit "
        f"object in the run repository ({tree}). A value assembled rather than "
        "copied passes every shape check and names nothing, so the store is "
        "asked about the value as cited and never about its form. Cite the "
        "commit the run actually wrote — `reckon crew recover` reports it as "
        "the run's next action — or pass --no-commit '<why>' to record "
        "deliberately that the commits are not being registered"
    )


def require_resolvable_presentation(
    run_id: str,
    record: Mapping[str, Any],
    presented: Iterable[str],
) -> None:
    """Refuse a presented commit that resolves to no object in the run's tree.

    A presentation is what the out-of-scope boundary check and the ledger
    resolve, so a presented value that names nothing is a defective citation
    and not a count short of the manifest's. The presentation is judged where
    it is read: ``crew complete`` queues a promotion rather than running one,
    so a guard that runs only on the drain refuses a request already written,
    on the service's turn instead of the caller's. Measured at the request
    boundary: a passing completion presenting one commit that resolves and a
    forty-character value that resolves nowhere, against a run whose pointer
    names a readable repository, answered ``{"ok": true, "phase":
    "promotion-requested"}`` and queued the value the boundary check cannot
    resolve.

    Every entry is read the way the ledger's commits field is: a citation is
    the ids it carries, so a worker's ``<id> <subject>`` log line, an entry
    holding several ids, and a ``commit: <id>`` list item all resolve. The two
    readers disagreeing refused a form the manifest field accepts: at the base
    revision a list entry reading ``e980cfa test: record candidate`` answered
    "presents ... as a commit, but that identifier does not resolve" while the
    manifest's own reader resolved the same entry.

    The refusal stays silent when the run's tree cannot be read, so a citation
    is never refused for a store nobody was able to ask about.
    """
    cited = [str(entry).strip() for entry in presented if str(entry).strip()]
    tree = _run_commit_directory(record) if cited else None
    if tree is None:
        return
    unresolved = [entry for entry in cited if not _entry_names_a_commit(tree, entry)]
    if unresolved:
        raise _unresolved_presentation_refusal(run_id, tree, unresolved)


def _require_gate_evidence(
    run_id: str,
    record: Mapping[str, Any],
    *,
    verdict: str,
    commits: tuple[str, ...],
    no_commit_reason: str,
) -> dict[str, Any] | None:
    """Refuse an uncited commitless gate, and report a presented shortfall.

    Gate correctness and integration completeness are two separate claims, and a
    ledger row must carry both: a gate can be independently defensible — the
    node's externally visible goal met, exit status 0 — while repository
    integration is recorded nowhere at all.

    A commitless promotion is normal: a report-only node produces a manifest and
    no commit, and that is its deliverable. The defect is narrower and it is
    measurable — a worktree whose HEAD has moved off its base *made* commits, so
    a passing gate citing none loses the binding between the ledger row and the
    work. Measured: one run promoted `gate: passed` with `commits: []` while its
    worktree held a commit unreachable from the integration branch. Only the
    workspace collector's `unintegrated` classification saved that work, and it
    would have gone the moment someone believed the ledger.

    Inferring this from the node's role or sandbox tier instead would refuse
    every honest commitless promotion, so it reads the repository rather than
    the metadata, and stays silent whenever it cannot measure.

    The other half of the same silence is a presentation that is short
    of the manifest's list, and it is the warn half of refuse-or-warn: a
    passing promotion whose presented commits do not cover the manifest's
    declared commits is reported — naming how many were presented, how many the
    manifest declared, and which revisions are outside the covered set — and
    never refused. The out-of-scope boundary check runs against the commits a
    promotion presents, so an incomplete presentation silently narrows that
    check. A presented commit covers itself and every commit in ``base..it``,
    because a run's work is the span its head sits on and not only the head
    itself: citing the tip of a delivery is a full presentation of it. A
    presented commit the manifest does not declare is the coordinator having
    declined the worker's revision, where the presented list is the one that
    resolves, so that shape is not reported: reporting it would name the list
    that resolves and recreate the confusion the counts cause. Only declared
    commits that resolve in the run's repository are compared, so a manifest
    quoting a revision that resolves nowhere is neither counted nor named as
    missing — it is not authoritative. The report is a returned value, never an
    exception: a shortfall must not turn a passing promotion into a failed one.

    A presented citation is the other half of that split and is refused rather
    than reported: the presented list is what the boundary check and the ledger
    resolve, so an entry that resolves to no object is a defective citation
    naming nothing, not a count short of the manifest's. Refusing it by value
    where the presentation is read keeps it from being filtered out of the
    comparison, which would leave the report resting on a set nothing can be
    found for. The refusal stays silent when the tree cannot be read, so a run
    whose worktree is already gone is not refused for a citation no store was
    asked about.
    """
    if verdict != "passed":
        return None
    if str(no_commit_reason).strip():
        # A stated reason says there is no commit to register, and it is the
        # form a read-only run promotes with. It is not a statement about the
        # run's worktree: a run that committed and then declares the commits
        # are not being registered would leave its work in no commit at all,
        # and the release step takes the worktree with it. The same guard the
        # unreasoned path applies is applied here, so the declaration form does
        # not become the way to promote a run whose work nothing points at.
        _require_worktree_at_its_base(run_id, record)
        return None

    # First ask the worker, because it already answered. The manifest's
    # `commits:` line is delivered evidence that Reckon holds and, until now,
    # discarded: a coordinator that omitted one flag produced a ledger saying
    # the node succeeded with nothing pointing at the work. Naming the exact
    # revisions is more use than describing the condition, so the manifest is
    # read before the repository check below. A run whose worktree was
    # reclaimed after it ended is read through its repository, which shares the
    # object store, so its citations resolve rather than going unmeasured.
    tree = _run_commit_directory(record)
    manifest_present, fresh = _manifest_freshness(record)
    delivered: dict[str, Any] = {}
    delivered_text = ""
    if manifest_present and fresh and tree is not None:
        try:
            delivered_text = Path(str(record["manifest_path"])).read_text(
                encoding="utf-8"
            )
            delivered = parse_manifest(delivered_text)
        except (OSError, KeyError, ValueError):
            delivered = {}
    # The manifest's commit entries are read through the one reader the landing
    # pass reads them with, so a worker's entry is one thing here and there. An
    # entry carrying the revision's subject after it, or several revisions on
    # one line, still names the revision it delivered; reading the entry whole
    # as a revision refused the deliveries the pass had just accepted.
    from reckon.crew.queue_landing import _delivered_revision

    declared = [
        revision
        for entry in (delivered.get("commits") or [])
        if (revision := _delivered_revision([str(entry)]))
    ]
    declared_absent = _commits_field_declares_absence(delivered_text, record)

    presented = [str(sha).strip() for sha in commits if str(sha).strip()]
    if presented:
        # A promotion that presents commits is the case the commitless guard
        # cannot see: its condition returns on any non-empty list, so a
        # presentation naming one commit of the manifest's declared eight
        # passes through untouched and the boundary check runs against the one.
        #
        # A presented identifier must resolve in the run repository like any
        # other citation: the presented list is the one the out-of-scope
        # boundary check and the ledger resolve, so a value that names nothing
        # is refused by value here rather than filtered out of the comparison
        # below, where a count would rest on an entry nothing can be found for.
        # The measurement is taken in a tree that can be read, which for a
        # reclaimed run is its repository rather than the worktree it no longer
        # has.
        if tree is None:
            # With no tree named, none of these citations can be measured, and
            # an unmeasured citation is not a failed one: this branch's subset
            # report is not written.
            return None
        unresolved_presented = [
            entry for entry in presented if not _entry_names_a_commit(tree, entry)
        ]
        # A commitless declaration the declaration parser recognises means the
        # run presents no commits rather than a value that names nothing: a
        # review writes `commits: none (review node; no repository change)`
        # because a review has no repository work to commit, and the prose the
        # list reader leaves behind is a declaration, not a citation. A word
        # that only begins with an absence word is still not a declaration, so
        # `nonesuch` is refused here as the citation attempt it looks like.
        if unresolved_presented and not declared_absent:
            raise _unresolved_presentation_refusal(run_id, tree, unresolved_presented)
        # A manifest citation that names nothing is measured here as it is on
        # the commitless branch. Without this, the resolving declared entries
        # form the comparison's declared set and an unresolvable sibling is
        # simply absent from it — counted nowhere, named nowhere, and the one
        # shape of a defective citation that reached the ledger unreported. The
        # presentation being short or declining the worker's revision does not
        # excuse it: a citation pointing at no object is a gap in the record
        # whether or not anything else about the presentation is wrong.
        unresolved_declared = (
            [] if declared_absent else _unresolved_citations(tree, declared)
        )
        if unresolved_declared:
            raise _unresolved_declaration_refusal(run_id, tree, unresolved_declared)
        resolving_declared = {
            canonical
            for candidate in declared
            for canonical in _entry_commit_ids(tree, candidate)
        }
        resolving_presented = {
            canonical
            for candidate in presented
            for canonical in _entry_commit_ids(tree, candidate)
        }
        # A manifest commit is short only when nothing the presentation names
        # covers it. Each presented commit covers itself and every commit in
        # base..it, so a coordinator citing the head of a five-commit delivery
        # covers the four beneath it and reports nothing. Equality is a full
        # presentation; a presented commit outside the declared list is the
        # coordinator declining the worker's revision, where the presented list
        # is the one that resolves, so that shape stays silent rather than
        # naming the commits the declined revision left behind.
        covered = _commits_a_presentation_covers(
            tree,
            str(record.get("base_sha") or "").strip(),
            resolving_presented,
        )
        presented_declines = bool(resolving_presented - resolving_declared)
        if resolving_presented and not presented_declines:
            missing = sorted(resolving_declared - covered)
            if missing:
                return {
                    "kind": "presented_commits_subset_of_manifest",
                    "presented": len(presented),
                    "declared": len(resolving_declared),
                    "missing": missing,
                    "message": (
                        f"run {run_id!r} has a passing gate presenting "
                        f"{len(presented)} commit(s) of the "
                        f"{len(resolving_declared)} its manifest declares, and "
                        "neither the presented commits nor their ancestors "
                        f"above the base cover: {', '.join(missing)}. The "
                        "out-of-scope boundary check runs against the presented "
                        "commits, so an incomplete presentation narrows it. This "
                        "is a report, not a refusal — present a commit covering "
                        "the rest, or the boundary check may not cover the "
                        "node's work"
                    ),
                }
        return None

    # An identifier a record cites must resolve in the store that owns it, and
    # the manifest's commit citations are the ones nothing else here resolves:
    # the presented list goes through `_resolve_commits`, while a declared one
    # reaches the record as text. A row that reads as evidence and points at
    # nothing is the defect this refusal exists for, so it is raised under the
    # citation's own name before the commitless guard below can answer with the
    # broader complaint that no commit was cited at all.
    unresolved = (
        [] if declared_absent or tree is None else _unresolved_citations(tree, declared)
    )
    if unresolved:
        raise _unresolved_declaration_refusal(run_id, tree, unresolved)

    # Only an entry that resolves to a real commit means Reckon is holding
    # something. The line is free text a worker wrote: a report-only node
    # writes `commits: none (repository worktree remained clean)`, which is
    # neither a revision nor an omission, and matching a literal "none"
    # would refuse it. Resolving instead of pattern-matching cannot make
    # that mistake.
    stated = (
        []
        if declared_absent or tree is None
        else [
            candidate
            for candidate in declared
            if candidate and _commit_resolves_in(tree, candidate)
        ]
    )
    if stated:
        raise CrewError(
            f"run {run_id!r} has a passing gate and cites no commit, but its "
            f"manifest records {len(stated)}: {', '.join(stated)}. Reckon is "
            "holding the answer and would discard it — the ledger row would "
            "say the node succeeded with nothing pointing at the work, and "
            "the commit would survive only as long as its worktree. Pass "
            "--commit for each, or --no-commit '<why>' to record "
            "deliberately that they are not being registered"
        )

    _require_worktree_at_its_base(run_id, record)
    return None


def _require_worktree_at_its_base(run_id: str, record: Mapping[str, Any]) -> None:
    """Refuse a promotion that cites no commit while the run's tree has one.

    A commitless promotion records the run as having produced no commit, and
    the base revision it was dispatched against is what the record names as its
    start. A worktree sitting on a commit past that base says the run made one,
    and nothing on the record says which: the ledger row would report a
    success pointing at nothing while the commit survives only as long as its
    worktree. The run's own tree is read rather than the repository's HEAD,
    the same reading every other guard here makes, because the repository
    belongs to a checkout this run did not work in. A record naming no base, or
    no readable worktree, is not measured here: a released worktree has nothing
    left to ask, and a blank field names nothing rather than the current
    directory.

    A review run is exempt because its worktree is the reviewed node's tree,
    checked out at the reviewed head rather than at the base the review was
    dispatched against: the head is the reviewed work, not a commit the review
    made, and the pointer carries it by design. Its deliverable is the stored
    record rather than a commit, so measuring its tree against the review's
    base would refuse every review promoted with a passing gate. A role that
    may not write repository paths is exempt for the same reason: it only reads
    the tree it grades, so a head above the run's base is the work under
    verification rather than work of its own. A role that may write the
    repository keeps the guard.
    """
    from reckon.crew.recovery import _pointer_role
    from reckon.crew.recovery_review_delivery import _is_review_run

    if _is_review_run(record):
        return
    if not role_may_write_repository_paths(_pointer_role(record)):
        return
    base = str(record.get("base_sha") or "").strip()
    worktree = _record_worktree(record)
    if not base or worktree is None:
        return
    head = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "HEAD"],
        cwd=worktree,
        capture_output=True,
        text=True,
        check=False,
    )
    tip = head.stdout.strip()
    if head.returncode or not tip or tip == base:
        return
    raise CrewError(
        f"run {run_id!r} has a passing gate and cites no commit, but its "
        f"worktree is at {tip[:12]} rather than its base {base[:12]}: it "
        "committed, and nothing on the record says what. Work left only in a "
        "worktree is discarded the moment someone believes the ledger. Cite the "
        "commit, or pass --no-commit '<why>' to record deliberately that this "
        "node's commits are not being registered"
    )


# The runner's result-count recogniser is the review module's, so the line that
# proves a command executed and the line a receipt's failure count is read from
# are recognised once.
_RUNNER_SUMMARY = review_module.RESULT_COUNT_RE


# A runner's own summary naming a nonzero failure or error count. The count is
# what makes it a failure statement; "0 failed" is a green run's summary and is
# deliberately not matched.
_RUNNER_FAILURE_SUMMARY = re.compile(r"\b[1-9]\d*\s+(?:failed|errors?)\b")


# A gate command that runs pytest is the one a pytest summary is owed by. The
# program may be reached through an interpreter, a runner or a wrapper, so the
# name is matched in any word of the command — but as the word naming the
# program, never as a fragment of a longer word. A promotion whose cited
# command is a file test over a path stored under a directory named for the
# runner (`…/pytest-of-<user>/…`) executes no pytest and reaches no summary,
# and reading that directory name as the program refused a defensible gate on
# a fact about where the evidence was kept rather than about what ran.
_PYTEST_PROGRAM = re.compile(r"pytest(?:[-.]\d[\w.]*)?")


def _command_runs_pytest(command: str) -> bool:
    """Whether a word of ``command`` names pytest as the program it invokes.

    A word names it when the word, read as a path, ends in the program's own
    name: ``pytest``, ``pytest-3.14``, ``/venv/bin/pytest``. A longer word that
    merely contains the name — a directory, a log file, an assertion's text —
    names something other than the program, so a command built out of such a
    word is not held to a pytest summary.
    """
    for word in str(command or "").split():
        if _PYTEST_PROGRAM.fullmatch(word.strip("'\"").rsplit("/", 1)[-1]):
            return True
    return False


_UNEXECUTED_EXIT_CODES = frozenset({126, 127})


def _log_shows_the_command_ran(log_text: str, recorded: int | None) -> bool:
    """Whether the log carries positive evidence the cited command executed.

    Two shapes count, and both are what a real capture produces: the runner's
    own result-count summary, and a terminal ``EXIT=<n>`` record from the
    capture shell, since writing that line means the shell returned from the
    command. An exit in ``_UNEXECUTED_EXIT_CODES`` is excluded, because that
    shell status is itself a statement that the command never started.
    """
    if _RUNNER_SUMMARY.search(log_text) is not None:
        return True
    return recorded is not None and recorded not in _UNEXECUTED_EXIT_CODES


def _first_command_not_found_line(log_text: str) -> tuple[int, str] | None:
    """The first line carrying the shell's own command-not-found diagnostic.

    Returns the one-based line number and the stripped line text, so the refusal
    can name exactly which line it matched rather than leaving the author to
    search a long log for the phrase.
    """
    for number, raw_line in enumerate(log_text.splitlines(), start=1):
        if re.search(r"\bcommand not found\b", raw_line):
            return number, raw_line.strip()
    return None


def _recorded_exit_status(log_text: str) -> int | None:
    """The status a shell capture recorder wrote, read from the log's tail.

    The capture convention this fleet documents is ``> log 2>&1; echo EXIT=$?``,
    which writes the command's own status as a final ``EXIT=<n>`` line. Only an
    end-of-log record is read: a status marker buried inside a runner's own
    output is not this check's evidence, so a passing log that merely mentions
    the token is left alone. The reader itself is
    :func:`reckon.crew.reports._terminal_exit_status`, so the fleet has one
    answer to what the terminal line says.
    """
    return _terminal_exit_status(log_text)


def _runner_reports_a_failed_run(log_text: str) -> bool:
    """Whether the test runner's own output in the log states that it failed.

    A capture convention appends a terminal ``EXIT=<n>`` line, but a capture
    that appends none leaves the shell's status unrecorded. The runner writes
    its own result either way: a nonzero count of failures or errors in its
    summary, or the list of ids it failed. Either is output only a run that
    executed and failed could produce, so it answers the same question the
    shell's status answers — did the run fail — without the status line. The
    identity of what failed is read separately from the ids, so a summary count
    here never stands in for one.
    """
    if review_module.gate_log_failure_ids(log_text):
        return True
    return _RUNNER_FAILURE_SUMMARY.search(log_text) is not None


def _control_run_shows_a_failure(log_text: str, recorded: int | None) -> bool:
    """Whether a declared mutation's log shows its run failed.

    Two independent records answer this, and either suffices. A terminal
    ``EXIT=<n>`` line is read first, because the shell wrote it only by
    returning from the command: a nonzero status is the shell stating the run
    failed, and ``EXIT=0`` is the shell stating it did not, so a status that is
    present always decides and is never overridden by text. When no status line
    was written, the runner's own output decides (``_runner_reports_a_failed_run``).
    A log that records neither states nothing, so it is not admitted.
    """
    if recorded is not None:
        return recorded != 0
    return _runner_reports_a_failed_run(log_text)


#: The largest file the control-log search will read. A run's directory carries
#: session JSON and stream captures beside its logs; a candidate is a text log,
#: so a file past this bound is not one and is skipped unread.
_CONTROL_LOG_READ_LIMIT_BYTES = 8 * 1024 * 1024


def _control_log_added_failure_ids(
    log_text: str, reference_ids: set[str] | None
) -> set[str]:
    """The failing ids a control log adds to the arm it is compared against.

    Admission rests on the facts the log's run recorded, never on its wording:
    the run failed and the log names at least one failing test id the reference
    arm passes. ``None`` for the reference means no arm was readable, so no
    comparison can be made and nothing is added.
    """
    if reference_ids is None:
        return set()
    recorded = _recorded_exit_status(log_text)
    if not _control_run_shows_a_failure(log_text, recorded):
        return set()
    ids = review_module.gate_log_failure_ids(log_text) or set()
    return set(review_module.failure_ids_covered(reference_ids, ids))


def _run_directory_control_log(
    directory: Path | None,
    *,
    reference_ids: set[str] | None,
    skip: Sequence[Path] = (),
) -> tuple[str, str] | None:
    """The first readable log beside the run's manifest that admits its control.

    A worker commonly keeps the red log in its run directory without naming it
    on the manifest line, and the declaration is discharged by the run it
    recorded rather than by the field's spelling. Every text file beside the
    manifest is offered to the same test the named log is held to — the run
    failed and it adds a failing id to the reference arm — so a log of the
    wrong mutation, or one whose run passed, is passed over rather than used.

    Files whose name carries ``control`` are offered first, then the rest in
    name order, so the choice among several admissible logs is deterministic
    and prefers the one a worker named for the purpose. ``skip`` holds paths
    already read, so a log that was offered and refused is not read twice.
    """
    if directory is None:
        return None
    try:
        if not directory.is_dir():
            return None
        entries = list(directory.iterdir())
    except OSError:
        return None
    skipped = {os.path.realpath(str(path)) for path in skip if str(path)}
    candidates: list[Path] = []
    for path in entries:
        try:
            if not path.is_file():
                continue
            if path.stat().st_size > _CONTROL_LOG_READ_LIMIT_BYTES:
                continue
        except OSError:
            continue
        if os.path.realpath(str(path)) in skipped:
            continue
        candidates.append(path)
    candidates.sort(
        key=lambda path: (0 if "control" in path.name.lower() else 1, path.name)
    )
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if _control_log_added_failure_ids(text, reference_ids):
            return text, str(path)
    return None


def _measured_control(
    run_id: str, record: Mapping[str, Any], test_files: Sequence[str]
) -> dict[str, Any] | None:
    """Run the declared mutation on the landing's measurement partition.

    A run that kept no log of its declared mutation has not produced the
    evidence its own landing needs, so the landing takes the reading itself:
    the node's tests are run over a checkout of the run's base revision, where
    the repair is absent, and the failure they report there is the control the
    log would have recorded. The reading is submitted to the configured
    measurement partition, the way an armed arm is.

    ``None`` means the run cannot be measured here — it names no worktree, base
    revision or armed command, or the base checkout fails — so the caller keeps
    the refusal it had.
    """
    from reckon.crew import landing_measure, queue_landing

    worktree = str(record.get("worktree") or "").strip()
    repository = str(record.get("repo") or "").strip()
    base_sha = str(record.get("base_sha") or "").strip()
    command = str(record.get("suite_command") or "").strip()
    tree = Path(worktree) if worktree else Path(repository)
    repo = Path(repository) if repository else tree
    if not (worktree and base_sha and command and tree.is_dir() and repo.is_dir()):
        return None
    try:
        timeout = queue_landing._measure_timeout(record)
        config = queue_landing._measure_config(record)
        with landing_measure.base_checkout(repo, base_sha, timeout) as base_tree:
            return landing_measure.control_mutation_observation(
                command=command,
                tree=tree,
                base_tree=base_tree,
                base_sha=base_sha,
                logs_dir=run_dir(run_id) / "landing-measure" / "control",
                test_files=test_files,
                timeout=timeout,
                project=str(record.get("project") or ""),
                config=config,
            )
    except (OSError, ValueError, landing_measure.BaseCheckoutError):
        return None


def _arm_describes_the_cited_log(
    arm: Mapping[str, Any], log_path: str, log_text: str | None
) -> bool:
    """Whether a suite arm names the log the gate cites.

    An arm states which log it observed by path or by digest. Only an arm that
    names this log is compared with it: an arm describing another run's log
    answers about that run, and holding it to this log's figures would refuse a
    receipt for a fact it never claimed.

    The two paths are compared by their resolved form, because the manifest and
    the gate citation are written by different hands: one may spell a log
    relatively and the other absolutely, and compared as text those are two
    files. ``log_text`` is the cited log's own content, needed for the digest
    comparison; ``None`` means the text could not be read here, so only the
    path can match — an unread log must not be compared against the digest of
    the empty string, which would name a log that has none of its content.
    """
    recorded_path = str(arm.get("log_path") or "").strip()
    if recorded_path and log_path:
        same_file = os.path.realpath(
            os.path.expanduser(recorded_path)
        ) == os.path.realpath(os.path.expanduser(log_path))
        if same_file:
            return True
    recorded_digest = str(arm.get("log_digest") or "").strip()
    if recorded_digest and log_text is not None:
        digest = hashlib.sha256(log_text.encode("utf-8")).hexdigest()
        if recorded_digest == digest:
            return True
    return False


def _log_failure_count(log_text: str) -> int | None:
    """The failure figure a gate log states, read in the log's own format.

    A pytest log states its own total on its summary line, so that figure is
    read as it always was. A ctest log states no such total: its last line
    carries a percentage, and its test programs print counts of their own
    (``0 failed`` among them), so the pytest reader matched a program's line
    and reported zero for a suite with failures. ctest's own count is the
    number of entries across its ``The following tests FAILED:`` blocks — one
    block per ctest invocation, so a multi-label gate contributes every label's
    failures — which is the same set the ids comparison reads, so the two
    figures cannot disagree about which tests failed.

    ``None`` means the log is in neither format and so states no count at all.
    The caller leaves the count uncompared rather than reading the absence as
    zero.
    """
    log_format = review_module._gate_log_format(log_text)
    if log_format is None:
        return None
    if log_format == "ctest":
        log_ids = review_module.gate_log_failure_ids(log_text)
        return None if log_ids is None else len(log_ids)
    return review_module.pytest_summary_failure_total(log_text)


def _text_the_receipt_describes(log_text: str) -> str:
    """The part of a gate log one receipt's figures describe.

    A receipt states the figures of the gate it ran. How much of the log those
    figures span is the log's own convention. A pytest log holds one run per
    attempt at the same suite, so the receipt describes the last of them, the
    one whose exit status the capture records at the tail. A ctest gate may
    invoke ctest once per label, appending one run per label into the same log,
    and there the labels are one gate rather than successive attempts:
    inherited failures in an earlier label belong to the receipt even when the
    final label is clean, so the whole log is what the receipt describes.
    A per-file pytest gate runs one process per file and appends every run into
    one log, marked by :func:`reckon.crew.review.per_file_gate_runs`; its files
    are one gate as well, so a file that failed before one that passed belongs
    to the receipt and the whole log is read.
    """
    if review_module.per_file_gate_runs(log_text) is not None:
        return log_text
    if review_module._gate_log_format(log_text) == "ctest":
        return log_text
    return review_module.last_run_text(log_text)


def _receipt_mismatches(
    arm: Mapping[str, Any] | None, log_path: str, log_text: str
) -> list[str]:
    """Name every figure in a suite arm the cited log does not agree with.

    The arm is the receipt: the exit status, the failure count and the failure
    ids a worker asserted for one gate. The log is the evidence. What the
    receipt describes depends on how its runner writes a log. A pytest log
    holding two runs holds two attempts at one suite, so its figures are the
    last run's, the one the status comes from: a receipt copied from the first
    run's figures beside the second run's status passes every check that reads
    only the tail. A ctest gate runs ctest once per label into one log, so its
    labels are one gate rather than successive attempts, and a receipt states
    the gate's figures whole — every label's failures together. Reading only the
    last label refuses an honest receipt whose gate inherited failures in an
    earlier label and ran clean in its final one.

    The failure count is read in the log's own format (``_log_failure_count``),
    so a ctest receipt is counted by its FAILED block rather than by a pytest
    summary line the log never prints.

    Each field is compared only when the arm records it, so an arm that states
    one figure is not refused for the absence of another. The ids are compared
    both ways through the review module's matcher, with the receipt as the ids
    a log entry must be covered by: a bare receipt id covers a qualified log id,
    and an id either side names alone is a mismatch.
    """
    if not isinstance(arm, Mapping):
        return []
    if not _arm_describes_the_cited_log(arm, log_path, log_text):
        return []
    read_text = _text_the_receipt_describes(log_text)
    mismatches: list[str] = []
    recorded_count = arm.get("failure_count")
    if isinstance(recorded_count, int) and not isinstance(recorded_count, bool):
        measured = _log_failure_count(read_text)
        if measured is not None and measured != recorded_count:
            mismatches.append(
                f"its failure_count records {recorded_count} and the log names "
                f"{measured} failed or errored test(s)"
            )
    recorded_ids = arm.get("failure_ids")
    if isinstance(recorded_ids, list) and all(
        isinstance(test_id, str) for test_id in recorded_ids
    ):
        log_ids = review_module.gate_log_failure_ids(read_text)
        if log_ids is not None:
            matched = review_module.failure_ids_match(recorded_ids, log_ids)
            if matched.unmatched_head:
                mismatches.append(
                    "the log reports "
                    f"{sorted(matched.unmatched_head)!r}, which its failure_ids "
                    "do not cover"
                )
            if matched.unmatched_base:
                mismatches.append(
                    f"its failure_ids name {sorted(matched.unmatched_base)!r}, "
                    "which the log does not report"
                )
    return mismatches


#: The name a review run's derived gate log is written under, inside that run's
#: own directory. The check a review promotes on is a statement about the record
#: the run delivered, so its evidence belongs with the run's other artifacts.
_REVIEW_GATE_LOG_NAME = "review-gate.log"


def _derived_review_gate_log(
    run_id: str,
    record_path: Path,
    *,
    command: str,
    status: str,
    findings: int,
    capture: bool = True,
) -> dict[str, Any]:
    """Capture a review's own gate check into a log, and report where it sits.

    A review run changes no code, so there is no suite for the integration
    re-run to execute at the integrated head, and the check its promotion cites
    is that the record it delivered still reads on disk. That check used to
    cite the record itself as its log, and a record is JSON that carries no
    terminal ``EXIT=<n>`` line — so a promotion derived its own check and then
    that check refused the derivation, reading a citation of the file a check
    opens as though it were the check's own capture.

    The check is performed here: ``test -s <record>`` is evaluated, and its
    outcome is written in the shape every reader of a cited log takes, ending
    in the terminal ``EXIT=<n>`` line those readers read the status from. The
    log lives in the review run's own directory and is rewritten only when its
    content would change, so a repeated promotion, or a dry run before one,
    leaves one log stating one outcome. It is written from the same values the
    promotion reports, so the log and the row that cites it cannot disagree.

    A run naming no id, or a directory that cannot be written, leaves the check
    with no log path at all: the promotion then meets the ordinary refusal that
    names the missing field, which is what an evidence path that cannot hold
    the evidence means. The exit status is always reported, because it is the
    check's own outcome rather than the log's. ``capture`` is false where the
    promotion already holds a log — the caller's flag, or one the manifest
    names — because that is the evidence the run re-executed, and reporting
    this path there would cite a log nothing points at.
    """
    try:
        passed = record_path.is_file() and record_path.stat().st_size > 0
    except OSError:
        passed = False
    exit_status = 0 if passed else 1
    result: dict[str, Any] = {"exit_status": exit_status}
    if not str(run_id).strip():
        return result
    text = (
        f"# command: {command}\n"
        "# check: that the review record this run delivered still reads on disk\n"
        f"review record: {record_path}\n"
        f"status: {status or '(none)'}\n"
        f"findings: {findings}\n"
        f"EXIT={exit_status}\n"
    )
    if not capture:
        # The promotion already holds a log the caller or the manifest named,
        # so that is the evidence cited; reporting this path would put a log
        # nothing points at on the record. The outcome is still the check's own.
        return result
    path = run_dir(run_id) / _REVIEW_GATE_LOG_NAME
    try:
        unchanged = path.is_file() and path.read_text(encoding="utf-8") == text
        if not unchanged:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    except OSError:
        return result
    result["log_path"] = str(path)
    return result


def _require_gate_log_agrees(
    run_id: str,
    gate_check: Mapping[str, Any] | None,
    record: Mapping[str, Any],
    *,
    verdict: str,
) -> None:
    """Refuse a passing gate whose cited log contradicts the asserted check.

    A promotion cites three pieces of evidence for a passing gate: the check
    command, its asserted exit status, and its captured log. A contradiction is
    refused before the ledger stores a verdict that downstream calibration and
    routing would otherwise treat as evidence.

    The record is read for the one arm that carries the run's own figures for
    that gate: the head arm of the suite pair the gate belongs to, selected by
    :func:`_suite_pair_for_gate`, so a gate on a further recorded pair is
    compared with that pair's head and not with the default pair's
    ``after_suite``, which describes another suite's run. Those figures — the
    exit status, the failure count and the failure ids — are the receipt, and
    the log is the evidence they claim: a receipt copied from the first of two
    runs in one log agrees with the tail's status while naming the other run's
    failures, which every check that reads only the tail would accept.

    It refuses on the following observable shapes and names which it found:

    * an empty log — a cited log file that resolves to no content evidences
      nothing, and the empty log itself is the contradiction. A path that
      cannot be read at promotion time is skipped rather than refused, because
      promotion may run from a machine the worker's log never reached; an
      absent log is the unfalsifiable-gate refusal's subject, not this one's.
    * a recorded exit status that contradicts the asserted one — a log whose
      terminal ``EXIT=<n>`` capture record differs from the asserted status
      has filed contradictory evidence.
    * a receipt figure the log does not agree with — the ``after_suite`` arm
      naming this log, when its failure count differs from the failed plus
      errored figure the log states in its own format, or its failure ids
      differ from the ids the log reports in either direction. Both are read
      from the run the receipt describes: the last attempt at a suite, or
      every marked file of a per-file gate, or every label of a ctest gate.
    * no evidence the command ran — a line carrying the shell's own
      command-not-found diagnostic, when the log carries nothing that shows a
      command did run, states the command never executed. A runner log may
      quote that phrase in fixture or assertion output, so the diagnostic is
      read only in the absence of a positive record: a terminal ``EXIT=<n>``
      capture line other than the two statuses that say the shell could not
      execute the command, or a runner's own result-count summary (``518
      passed, 20 failed``), either of which shows the command executed and its
      output was captured. When the diagnostic is the only evidence, the
      refusal names the matched line and its one-based line number.
    * no terminal exit record, read through
      :func:`reckon.crew.reports._terminal_exit_status` rather than by a
      second reader of the same line. The command-not-found refusal above is
      asked first, because a log whose only content is that diagnostic is
      better named by it than by the record the capture never reached.
    * a pytest gate whose last run reached no pytest summary — such a run did
      not finish, so its tail states a status for a suite that never reported
      one. A per-file gate is held the same way for every file it marks: a
      file that reached no summary leaves the gate unmeasured. A command that
      does not run pytest is not held to a pytest summary.
    """
    if verdict != "passed" or not isinstance(gate_check, Mapping):
        return
    log_path = str(gate_check.get("log_path") or "").strip()
    if not log_path:
        # Only a digest was cited; there is no text to contradict the claim.
        return
    try:
        log_text = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    if not log_text.strip():
        raise CrewError(
            f"run {run_id!r} asserts gate 'passed' but its cited log "
            f"{log_path!r} is empty: a check that captured nothing evidences "
            "nothing, and the empty log contradicts the passing verdict. "
            "Found: an empty log. Re-run the check and cite its full captured "
            "output with --gate-log-path, or re-promote with the verdict the "
            "evidence actually records"
        )
    recorded = _terminal_exit_status(log_text)
    asserted = gate_check.get("exit_status")
    if (
        isinstance(asserted, int)
        and not isinstance(asserted, bool)
        and recorded is not None
        and recorded != asserted
    ):
        raise CrewError(
            f"run {run_id!r} asserts gate 'passed' with exit status {asserted} "
            f"but its cited log {log_path!r} records EXIT={recorded}: the log "
            "contradicts the asserted status. Found: a recorded exit status "
            "that contradicts the asserted one. Re-run the check and cite its "
            "log, or re-promote with the verdict the evidence actually shows"
        )
    not_found = _first_command_not_found_line(log_text)
    if not_found is not None and not _log_shows_the_command_ran(log_text, recorded):
        number, line = not_found
        raise CrewError(
            f"run {run_id!r} asserts gate 'passed' but its cited log "
            f"{log_path!r} carries the shell's 'command not found' "
            f"diagnostic at line {number}: {line!r}, and shows nothing else "
            "that a command ran. The command never ran, so the log is no "
            "evidence of the pass being asserted. Found: no evidence the "
            "command ran. Re-run the check and cite its log, or re-promote "
            "with the verdict the evidence actually shows"
        )
    if recorded is None:
        raise CrewError(
            f"run {run_id!r} asserts gate 'passed' but its cited log "
            f"{log_path!r} carries no terminal EXIT=<n> line: the capture "
            "convention is what records the command's own status, so a log "
            "without one states no status at all and the asserted exit status "
            "is compared with nothing. Found: a cited log with no exit record. "
            "Re-run the check as `> log 2>&1; echo EXIT=$?` and cite that log, "
            "or re-promote with the verdict the evidence actually shows"
        )
    manifest = _fresh_manifest(record)
    selected = _suite_pair_for_gate(manifest, gate_check)
    arm = selected[1] if selected is not None else None
    mismatches = _receipt_mismatches(arm, log_path, log_text)
    if mismatches:
        arm_name = selected[3] if selected is not None else "after_suite"
        raise CrewError(
            f"run {run_id!r} asserts gate 'passed' and its cited log "
            f"{log_path!r} does not agree with the {arm_name} arm that "
            f"describes it: {'; '.join(mismatches)}. Found: a receipt figure "
            "that disagrees with its log. The arm and the log are two records "
            "of one gate, and a figure only one part of the log could produce "
            "is a receipt copied from another. Correct the arm to the figures "
            "the log reports, or re-run the gate into its own log"
        )
    command = str(gate_check.get("command") or "").strip()
    if (
        _command_runs_pytest(gate_check.get("command") or "")
        and review_module.pytest_summary_failure_total(log_text) is None
    ):
        raise CrewError(
            f"run {run_id!r} asserts gate 'passed' but its cited log "
            f"{log_path!r} reaches no pytest summary for a command that "
            f"runs pytest ({command!r}): the run stopped before its own "
            "result, so its exit record states a status for a suite that "
            "never reported one. Found: a pytest gate whose last run "
            "reached no pytest summary. Finish the run and cite its log, "
            "or cite the command that produced the run the log records"
        )


_SUITE_ARM_NAMES = ("baseline_suite", "after_suite")


def _merged_primary_revision(record: Mapping[str, Any], head: str = "") -> str:
    """The newest primary ancestor explicitly merged into the run after dispatch.

    Read merge parents rather than today's primary tip: primary may have moved
    since the repair, and an unmerged failure there cannot excuse this run.
    A merge parent must belong to primary and advance the dispatch base.
    """
    from reckon.crew.promotion_records import _run_head, _scope_tree

    tree = _scope_tree(record)
    repo = str(record.get("repo") or "").strip()
    base = str(record.get("base_sha") or "").strip()
    if tree is None or not repo or not base:
        return ""
    head = head or _run_head(record)
    primary = _commit_canonical_id(Path(repo), "HEAD")
    if not head or not primary:
        return ""
    history = subprocess.run(
        [
            "git",
            "rev-list",
            "--first-parent",
            "--merges",
            "--parents",
            f"{base}..{head}",
        ],
        cwd=tree,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if history.returncode:
        return ""
    for line in history.stdout.splitlines():
        for parent in line.split()[2:]:
            if (
                parent != base
                and _revision_is_ancestor(tree, base, parent)
                and _revision_is_ancestor(tree, parent, primary)
            ):
                return parent
    return ""


def _armed_delta_owns_gate(record: Mapping[str, Any], gate: Mapping[str, Any]) -> bool:
    """Whether the mandatory armed delta will judge this exact gate's failures.

    An imported primary can be newer than the recorded baseline. Its reading
    belongs to the armed evaluator, which can schedule it or report a dry-run
    measurement without changing state. Only that evaluator's own gate may
    defer the verdict check; unrelated commands keep their independent guard.
    """
    from reckon.crew.promotion_records import (
        _arm_command_matches,
        _scope_tree,
        _scoped_suite_command,
    )

    command = _scoped_suite_command(record)
    manifest = _fresh_manifest(record)
    after = manifest.get("after_suite") if manifest else None
    return bool(
        command
        and isinstance(after, Mapping)
        and after.get("completed") is True
        and _head_arm_cites_gate(after, gate)
        and _arm_command_matches(
            str(gate.get("command") or ""), [command], _scope_tree(record)
        )
        and _merged_primary_revision(record)
    )


def _gate_cited_log_text(gate_check: Mapping[str, Any] | None) -> str | None:
    """The text of the log a gate cites, or ``None`` when it cannot be read here.

    The pair selector and the failure-id reader both need the log the gate
    cites: one to compare a digest against, the other to read its failing ids.
    An absent citation and an unreadable one are the same absence of text, and
    each caller decides what that means for its own comparison.
    """
    raw = (
        str(gate_check.get("log_path") or "").strip()
        if isinstance(gate_check, Mapping)
        else ""
    )
    if not raw:
        return None
    try:
        return Path(raw).expanduser().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _head_arm_log_failure_ids(gate_check: Mapping[str, Any] | None) -> set[str] | None:
    """The failing ids the head arm's log reports, or ``None`` when it is unreadable.

    The head arm of a gated measurement is the run's own check, so its log is
    the one the promotion cites: the failings are read through the review
    module's format-aware reader, so a ctest head log's failure block is read
    the way the review reads it and one log cannot be read two ways. A citation
    that names no path, one that cannot be read from here, or a log in neither
    recognised format reports ``None`` rather than an empty set — an unread log
    is not a log that failed nothing, and the red-base clause, taken over an
    empty set, would claim exactly that. Returning ``None`` here rather than the
    empty set the control reader returns is why this reader calls the
    format-aware reader directly: the two need the same ids but not the same
    reading of an unreadable log.
    """
    log_text = _gate_cited_log_text(gate_check)
    if log_text is None:
        return None
    return review_module.gate_log_failure_ids(log_text)


def _head_arm_cites_gate(head: Any, gate_check: Mapping[str, Any] | None) -> bool:
    """Whether a pair's head arm is the observation the gate's log records.

    The arm names its log by path or by digest, and the gate cites its log the
    same two ways, so the match is asked on whichever the gate carries: a gate
    that names a path is matched through :func:`_arm_describes_the_cited_log`,
    which reads the log once for the digest leg, and a gate that cites only a
    digest is matched against the arm's digest. An arm with neither, and a gate
    citing neither, match nothing.
    """
    if not isinstance(head, Mapping) or not isinstance(gate_check, Mapping):
        return False
    gate_log = str(gate_check.get("log_path") or "").strip()
    if gate_log:
        return _arm_describes_the_cited_log(
            head, gate_log, _gate_cited_log_text(gate_check)
        )
    gate_digest = str(gate_check.get("log_digest") or "").strip()
    recorded = str(head.get("log_digest") or "").strip()
    return bool(gate_digest) and recorded == gate_digest


def _recorded_suite_pairs(
    manifest: Mapping[str, Any] | None,
) -> list[tuple[str, Any, Any]]:
    """The further suite pairs a manifest records, as ``(name, base, head)``.

    A run that measures more than one suite records each further pair under the
    manifest's ``suite_pairs`` mapping from a pair name to its ``base`` and
    ``head`` arms. An entry that is not a mapping carries no arms and is not a
    pair, so it is skipped rather than read as one; a manifest recording no such
    field yields no pairs at all.
    """
    if not isinstance(manifest, Mapping):
        return []
    recorded = manifest.get("suite_pairs")
    if not isinstance(recorded, Mapping):
        return []
    pairs: list[tuple[str, Any, Any]] = []
    for name, pair in recorded.items():
        if not isinstance(pair, Mapping):
            continue
        pairs.append((str(name), pair.get("base"), pair.get("head")))
    return pairs


def _suite_pair_for_gate(
    manifest: Mapping[str, Any] | None, gate_check: Mapping[str, Any] | None
) -> tuple[Any, Any, str, str] | None:
    """The suite pair a gate is measured against.

    Returns ``(base_arm, head_arm, base_name, head_name)``, and ``None`` when
    there is no manifest to read. The two names are the fields the arms were
    found in, quoted by the refusal so a reader is sent to the field the base
    sits in rather than to a default pair the run never recorded — a further
    pair's arm is named ``suite_pairs.<pair>.base`` or ``.head``.

    A gate belongs to the pair whose head arm cites the gate's own log: a run
    may measure several suites, each with its own inherited failures, and
    judging a second suite's gate against the default pair's base reads every
    one of those inherited ids as added. The arm is matched by the rule
    :func:`_arm_describes_the_cited_log` already owns — by path, resolved so a
    relative and an absolute spelling of one file agree, or by digest — so an
    arm naming its log by digest alone is matched rather than silently falling
    back to the default pair.

    The default ``baseline_suite``/``after_suite`` pair is asked first and stays
    the fallback, so a manifest that records no further pairs — and one whose
    head arms cite other logs — is measured exactly as it was before the field
    existed. A gate that cites neither a log path nor a digest selects the
    default pair, because there is nothing to match a recorded pair's head
    against.
    """
    if not isinstance(manifest, Mapping):
        return None
    base_name, head_name = _SUITE_ARM_NAMES
    for name, base, head in [
        (base_name, manifest.get(base_name), manifest.get(head_name)),
        *_recorded_suite_pairs(manifest),
    ]:
        if _head_arm_cites_gate(head, gate_check):
            if name in _SUITE_ARM_NAMES:
                return base, head, base_name, head_name
            return base, head, f"suite_pairs.{name}.base", f"suite_pairs.{name}.head"
    return manifest.get(base_name), manifest.get(head_name), base_name, head_name


def _red_base_uncovered_ids(
    record: Mapping[str, Any], gate_check: Mapping[str, Any] | None
) -> set[str] | None:
    """The head failure ids the run's red baseline does not cover, or ``None``.

    A gate is judged here by its delta against its base, so a nonzero exit
    beside a passing verdict is admitted only when the manifest records a
    baseline observation that is itself red — a nonzero exit status — whose
    recorded failure ids cover every id the head arm's log reports, and when
    both arms declare their runs complete. The covering is asked once, of the
    review module's ``failure_ids_covered``: a manifest records a bare test
    name where a gate log writes the qualified id, and the two are one test.

    The head ids are read from the cited gate log's own ``FAILED``/``ERROR``
    lines, never from the manifest's ``after_suite`` list: the manifest is the
    run's own record, so a failure left out of it would read as zero added
    while the log beside it names the id. Completion is asked of both arms as a
    literal ``True``, never a truthy stand-in, the way the strict arm validator
    asks it. An interrupted arm lists only the failures it reached before it
    stopped: a short baseline then covers every id an unfinished head recorded
    while the comparison itself says nothing about what the head added. Every
    condition is asked of the run's own records, never inferred: a manifest
    that records no arm, an arm that does not declare completion, a baseline
    with no readable status or no readable list of failure ids, and a head log
    that cannot be read each leave the delta unmeasured and report ``None``.
    The empty set means the comparison was made and found nothing uncovered,
    which is a different fact from a comparison that could not be made.

    The pair compared with is the one the gate belongs to, read by
    ``_suite_pair_for_gate``: a run that measured more than one suite records
    each further pair under ``suite_pairs``, and a gate on a second suite judged
    against the default pair's base reads that suite's inherited failures as
    added. A gate whose log matches no recorded pair's head falls back to the
    default pair, which is the behaviour a manifest recording no further pairs
    keeps unchanged.
    """
    manifest = _fresh_manifest(record)
    if manifest is None:
        return None
    selected = _suite_pair_for_gate(manifest, gate_check)
    if selected is None:
        return None
    baseline, after, _base_name, _head_name = selected
    if not isinstance(baseline, Mapping) or not isinstance(after, Mapping):
        return None
    for arm in (baseline, after):
        if arm.get("completed") is not True:
            return None
    base_exit = baseline.get("exit_status")
    if isinstance(base_exit, bool) or not isinstance(base_exit, int) or base_exit == 0:
        return None
    base_ids = baseline.get("failure_ids")
    if not isinstance(base_ids, list) or any(
        not isinstance(test_id, str) or not test_id.strip() for test_id in base_ids
    ):
        return None
    canonical_base = [
        review_module.canonical_node_id(test_id.strip()) for test_id in base_ids
    ]
    head_ids = _head_arm_log_failure_ids(gate_check)
    if head_ids is None:
        return None
    return review_module.failure_ids_covered(canonical_base, head_ids)


def _zero_added_against_a_red_base(
    record: Mapping[str, Any], gate_check: Mapping[str, Any] | None
) -> bool:
    """Whether the run's own manifest shows a red base the head did not worsen.

    The delta is measured by ``_red_base_uncovered_ids``; only a comparison
    that was made and left nothing uncovered is zero added against a red base.
    ``None`` is an unmeasured delta, and an unmeasured delta cannot license a
    passing verdict, so it reads as refused here exactly as it does today.
    """
    return _red_base_uncovered_ids(record, gate_check) == set()


def _arm_without_completion(
    manifest: Mapping[str, Any] | None,
    gate_check: Mapping[str, Any] | None = None,
) -> str | None:
    """Name the first recorded suite arm that does not declare its run complete.

    The refusal beside a nonzero exit status names the arm whose withheld
    completion is what the admission turned on, so a reader knows which
    observation to finish and record. Only an arm the manifest actually
    records can be named: an arm that is absent is not an arm that omitted the
    key, and calling it uncompleted would state a fact its absence does not.

    The arms named are those of the pair the gate is measured against, so a gate
    on a further recorded pair names that pair's own arm rather than the
    default pair's, which the run may have completed and left alone.
    """
    if manifest is None:
        return None
    selected = _suite_pair_for_gate(manifest, gate_check)
    if selected is None:
        return None
    base, head, base_name, head_name = selected
    for name, observation in ((base_name, base), (head_name, head)):
        if not isinstance(observation, Mapping):
            continue
        if observation.get("completed") is not True:
            return name
    return None


def _missing_suite_arms_clause(
    manifest: Mapping[str, Any] | None,
    gate_check: Mapping[str, Any] | None = None,
) -> str:
    """Name the arm shapes the pair a gate is measured against lacks.

    A passing verdict beside a nonzero exit can only be the delta verdict when
    the run records both arms of the pair the gate belongs to, and a manifest
    recording neither has no delta to read: the refusal says so rather than
    leaving the reader to infer it from a rule about arms that are not there.
    The shape each arm takes is read from
    ``ledger.suite_observation_missing_fields`` rather than restated, so a field
    added to the arm's contract is named here without a second edit.

    A manifest that records further pairs whose head arms cite other logs is
    named as such: the gate matched none of them, so the default pair is what it
    would have been compared with, and saying only that the default arms are
    absent would leave the recorded pairs looking unread.
    """
    if isinstance(manifest, Mapping) and any(
        manifest.get(name) is not None for name in _SUITE_ARM_NAMES
    ):
        return ""
    recorded = _recorded_suite_pairs(manifest)
    if recorded:
        names = ", ".join(repr(name) for name, _base, _head in recorded)
        return (
            ", and the manifest records further suite pairs "
            f"({names}) whose head arms cite no log this gate names, so the "
            "default pair is the one this gate falls back to and the manifest "
            "records neither a 'baseline_suite' nor an 'after_suite' arm to "
            "read a delta against"
        )
    shapes = "; then ".join(
        ", ".join(ledger_module.suite_observation_missing_fields({}, name=name))
        for name in _SUITE_ARM_NAMES
    )
    return (
        ", and the manifest it promotes records neither a 'baseline_suite' nor "
        "an 'after_suite' arm, so it holds no suite observation to read a delta "
        f"against: each arm takes the fields {shapes}"
    )


_UNCOVERED_IDS_SHOWN = 20


def _uncovered_ids_clause(uncovered: set[str] | None) -> str:
    """Name the head ids a red baseline does not cover, for the refusal.

    A refusal that says the baseline did not cover the head, without naming
    what was left uncovered, sends the reader back to the log to find the same
    ids. At most a screenful is listed and the rest counted, so a head that
    failed hundreds of tests still produces a refusal a reader can act on.
    """
    if not uncovered:
        return ""
    ordered = sorted(uncovered)
    shown = ", ".join(repr(test_id) for test_id in ordered[:_UNCOVERED_IDS_SHOWN])
    remainder = len(ordered) - _UNCOVERED_IDS_SHOWN
    rest = f" and {remainder} more" if remainder > 0 else ""
    return (
        f", and the head arm's log reports {len(ordered)} failure id(s) the "
        f"baseline arm's failure_ids do not cover: {shown}{rest}"
    )


def _require_verdict_matches_exit_status(
    run_id: str,
    record: Mapping[str, Any],
    gate_check: Mapping[str, Any] | None,
    *,
    verdict: str,
) -> None:
    """Refuse a passing verdict recorded beside a nonzero exit status.

    The verdict and the exit status are two statements about one run, and a
    check that reads only the log's terminal ``EXIT=<n>`` record cannot compare
    them: a log whose command wrote no such line records no status at all, so
    the comparison short-circuits on the missing record and a passing verdict
    sits beside a nonzero status unreported. The asserted status is therefore
    compared with the verdict directly, whether or not the log carries an exit
    record of its own.

    The one pair admitted is the repository's own delta rule: an armed run
    whose manifest records a red baseline covering every id the head arm's log
    reports — both arms declaring their runs complete — measures zero added
    against that base, so its passing verdict is the delta verdict and not a
    contradiction. The admission is read from the run's records by
    ``_red_base_uncovered_ids``, and only the empty set — a comparison that was
    made and left nothing uncovered — is admitted. Everything else refuses,
    naming both the verdict and the status. When the comparison was made and
    left ids uncovered, the refusal names them, at most twenty with a count of
    the rest, so a reader sees which head failures the baseline does not
    account for. When no comparison could be made, the refusal names the arm
    whose withheld completion is what the admission turned on, when there is
    one, and gives the red-base rule instead of an id list.
    """
    if verdict != "passed" or not isinstance(gate_check, Mapping):
        return
    asserted = gate_check.get("exit_status")
    if isinstance(asserted, bool) or not isinstance(asserted, int) or asserted == 0:
        return
    if _armed_delta_owns_gate(record, gate_check):
        return
    uncovered = _red_base_uncovered_ids(record, gate_check)
    if uncovered == set():
        return
    fresh_manifest = _fresh_manifest(record)
    incomplete = _arm_without_completion(fresh_manifest, gate_check)
    missing_arms = _missing_suite_arms_clause(fresh_manifest, gate_check)
    withheld = (
        ""
        if incomplete is None
        else (
            f", and the {incomplete} arm it records does not declare "
            "completed: true, so that arm never reached its suite's summary "
            "line and its list of failures is not the set it measured"
        )
    )
    named = _uncovered_ids_clause(uncovered)
    raise CrewError(
        f"run {run_id!r} asserts gate 'passed' beside exit status {asserted}: a "
        "passed verdict states the check succeeded and a nonzero exit status "
        "states it did not, so the row would record two contradictory readings "
        f"of one run. Found: gate 'passed' with a nonzero exit status, "
        f"'{asserted}'{withheld}{named}{missing_arms}. Re-promote with the verdict the evidence "
        "shows, or — when the base this check measures against is itself red, "
        "the head adds no failure to it, and both suite arms record "
        "completed: true — the passing verdict states the zero added against "
        "that base"
    )


def _promoted_worker_exit(run_id: str) -> dict[str, Any] | None:
    """The worker's exit record, read verbatim from the run directory.

    A CLI dispatch's supervisor writes ``exit.json`` beside the worker it spawned.
    Promotion releases the run's live pointer and its worktree, but not the run
    directory: that survives, ``exit.json`` with it, until ``crew gc`` prunes it
    on a retention window, so the ledger row is the durable copy once gc runs.
    The row carries this promotion's copy under ``worker_exit`` when the file
    exists, and carries no such key when it does not: an empty key would read as
    the supervisor having run and recorded nothing, which is the opposite of a run
    whose supervisor never wrote a record.

    A file that exists but cannot be read or parsed as a JSON object is treated
    as absent rather than propagated as a failure: a corrupt file is not
    promoted into the durable row, and a run whose exit record is damaged still
    promotes on its gate evidence rather than being refused by an instrument.
    """
    try:
        data = json.loads((run_dir(run_id) / "exit.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return dict(data) if isinstance(data, Mapping) else None


def _recorded_disposition(record: Mapping[str, Any]) -> str:
    """The disposition verb a live pointer carries, empty when it carries none.

    ``record_run_disposition`` writes the verb a coordinator recorded for why a
    pointer may outlive its session, and the pointer is the only copy: this
    promotion deletes it, so a row that does not read the verb here has lost
    the distinction between a run that was deliberately disposed of and one
    that simply disappeared. A pointer with no such block, or one whose kind is
    empty, is a run that carried no recorded disposition rather than a defect —
    the verb is not inferred from anything else.
    """
    recorded = record.get("closure_disposition")
    if not isinstance(recorded, Mapping):
        return ""
    return str(recorded.get("kind") or "").strip()


from reckon.crew.promotion_checks import (
    _fresh_manifest,
)
from reckon.crew.promotion_release import (
    _record_tree,
    _record_worktree,
)
from reckon.crew.promotion_scope import (
    _changed_paths_declare_no_paths,
    _changed_paths_inside_repository,
    _commit_parents,
    _is_shadow,
    _merge_revisions,
    _repository_scope_paths,
    _revision_is_ancestor,
    _scope_worktree,
)
