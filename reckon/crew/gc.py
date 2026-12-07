import bisect
import contextlib
import json
import os
import re
import shlex
import shutil
import socket
import stat
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TextIO

from reckon import review_tiers
from reckon.crew.routing import (
    STREAM_DERIVED_FIELDS,
    UTC,
    WORKTREE_TRASH_DIRNAME,
    Any,
    CrewError,
    GcSweepError,
    Path,
    _clear_run_lock,
    _extraction_report,
    _figure_retention,
    _git,
    _inspect_workspace,
    _iso_ctime,
    _ledger_index_locked,
    _ledgered_records,
    _ledgered_run_ids,
    _live_pointer_worktrees,
    _pin_archived_commits,
    _pinnable_unique_commits,
    _plan_review_raw_reports,
    _pointer_lock,
    _project_ledger_paths,
    _registered_worktrees,
    _releasable_roots,
    _release_worktree_whole,
    _residue_run_record,
    _run_directory_extractions,
    _run_report_trees,
    _run_worktree_path,
    _save_and_release_worktree,
    _shadow_patch_retained,
    _shadow_worktree_records,
    _stale_run_locks,
    _unledgered_run_directories,
    _workspace_roots,
    datetime,
    ledger,
    list_live,
    runs_dir,
    timedelta,
    timezone,
)
from reckon.crew.runs import (
    pointer_path,
    read_pointer,
    record_process_alive,
)
from reckon.run_store import INCREMENTAL_VACUUM_PAGES, RETIREMENT_BATCH_SIZE

# The scratch a harness plants in every worktree it provisions: the agent home
# a worker runs against, and the directory carrying the run's own harness
# record. Both are untracked by construction and neither is part of what a run
# delivered, so a tree holding nothing else is still integrated.
_HARNESS_SCRATCH_DIRS: frozenset[str] = frozenset({"codex-home", "harness"})


def _harness_scratch_entry(code: str, path: str) -> bool:
    """Whether one status entry names harness scratch rather than tree content.

    Only an untracked entry at the worktree root qualifies: the harness creates
    these directories there itself, while a nested path merely carrying the
    same name, or a tracked file a run modified, is the run's own work.
    """
    return code == "??" and path.partition("/")[0] in _HARNESS_SCRATCH_DIRS


def _gc_projects(repo: Path, project: str | None) -> list[str]:
    """Return the project names whose ledgers a gc pass reads."""
    if project:
        return [project]
    state_root = repo / "docs" / "state"
    if state_root.is_dir():
        return sorted(path.name for path in state_root.iterdir() if path.is_dir())
    return []


# What `--apply` removes, and why each of the rest stays. Kept beside the removal
# branch so the report and the behaviour cannot drift: a classification named
# here as reclaimable must be one that branch acts on.
RECLAIMABLE_CLASSES = ("integrated", "disposable", "dirty-integrated")


WITHHELD_REASONS = {
    "dirty": (
        "uncommitted changes in the worktree; commit or discard them, and "
        "nothing reclaims a worktree holding work that exists nowhere else"
    ),
    "unintegrated": (
        "its HEAD is not reachable from the integration revision, so removing "
        "it would destroy the only copy of that commit; merge it or discard it "
        "deliberately"
    ),
    "live-referenced": (
        "a live run pointer still claims this worktree; reconcile or stop that "
        "run first"
    ),
}


# Where a release with the archive option keeps a worktree's commits. One ref
# per worktree directory name; the ref is what keeps the commits reachable
# after the tree is gone, so it must be created before the removal, not after.
ARCHIVE_REF_PREFIX = "refs/reckon/archive/"


def _sweep_trash_directories(
    trash_roots: Iterable[Path],
    *,
    apply: bool,
    announce: TextIO | None = None,
    labels: Sequence[str] | None = None,
    owned: Iterable[Path] = (),
) -> list[dict[str, Any]]:
    """Remove every directory a release left behind in a worktree trash root.

    Trash is written only after a release has moved a tree off its registered
    path and deregistered it, so removing it cannot strand a registered tree; a
    pass that runs with ``apply`` deletes each directory and names it.

    ``labels`` confines the sweep to the trash one run left behind. A release
    names its trash ``<label>-<stamp>``, where the label is the releasing
    run's id when it had one and the tree's own directory name otherwise, so an
    entry belongs to a run only when its name carries one of those labels.
    Without ``labels`` every entry is taken, which is what an unscoped pass
    means. ``owned`` names directories this same pass moved aside, so a copy
    whose own deletion failed is still reclaimed by the run that made it.
    """
    prefixes = tuple(f"{label}-" for label in labels) if labels is not None else None
    exact_owned = {Path(path) for path in owned}
    rows: list[dict[str, Any]] = []
    for trash_root in trash_roots:
        if not trash_root.is_dir():
            continue
        for entry in sorted(trash_root.iterdir()):
            if not entry.is_dir() or entry.is_symlink():
                continue
            if (
                prefixes is not None
                and entry not in exact_owned
                and not any(entry.name.startswith(prefix) for prefix in prefixes)
            ):
                continue
            row: dict[str, Any] = {"path": str(entry), "removed": False}
            if apply:
                try:
                    shutil.rmtree(entry)
                except OSError as exc:
                    row["error"] = str(exc)
                else:
                    row["removed"] = True
                    print(
                        f"removed worktree trash {entry}", file=announce or sys.stdout
                    )
            rows.append(row)
    return rows


def _trash_scope_labels(
    run_id: str | None, confined_to: Path | None
) -> tuple[str, ...] | None:
    """The trash labels a run-scoped sweep may take, or ``None`` when unscoped.

    A release writes its trash as ``<label>-<stamp>`` with the run's id when it
    had one and the tree's own directory name otherwise, so a run owns the trash
    carrying its id and the trash carrying the name of the tree its own records
    point at. Anything else in a trash root belongs to another run and is left.
    ``None`` is the whole-root sweep an unscoped pass means.
    """
    if not run_id:
        return None
    labels = [run_id]
    if confined_to is not None and confined_to.name not in labels:
        labels.append(confined_to.name)
    return tuple(labels)


def _sweep_worktree_trash(
    repo: Path,
    *,
    apply: bool,
    announce: TextIO | None = None,
    labels: Sequence[str] | None = None,
    owned: Iterable[Path] = (),
) -> list[dict[str, Any]]:
    """Sweep this checkout's trash roots, named through git."""
    return _sweep_trash_directories(
        (root / WORKTREE_TRASH_DIRNAME for root in _releasable_roots(repo)),
        apply=apply,
        announce=announce,
        labels=labels,
        owned=owned,
    )


def _mounted_trash_roots(repo: Path) -> list[Path]:
    """The trash roots of a mounted project, named without asking git.

    A managed root names each checkout's trees by a digest of its git directory,
    which only git can compute, so the hourly pass reads the root one level deep
    instead. That is one directory listing per project and starts no git
    process, which is what keeps the pass cheap whatever a checkout carries.
    """
    override = os.environ.get("RECKON_WORKTREE_ROOT")
    managed = (
        Path(override).expanduser().resolve()
        if override
        else repo.parent / ".reckon-worktrees"
    )
    candidates = [managed, Path(tempfile.gettempdir()) / "reckon-worktrees"]
    roots: list[Path] = []
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        roots.extend(
            entry / WORKTREE_TRASH_DIRNAME
            for entry in sorted(candidate.iterdir())
            if entry.is_dir()
        )
    # A worker's own `git worktree add` puts a tree inside its run directory,
    # and that root's trash is shared by every project on this host.
    roots.append(runs_dir() / WORKTREE_TRASH_DIRNAME)
    return roots


# The extraction's reason is held in its own constant rather than joining
# WITHHELD_REASONS: that mapping is asserted to name exactly the worktree-rule
# vocabulary, and an extraction is not a worktree rule — it has no commit to
# judge, only a kind to report.
RUN_DIRECTORY_EXTRACTION_REASON = (
    "a plain extraction with no git directory, so it has no commit to judge "
    "by containment; it is never removed, only reported"
)


# A registered worktree whose directory is gone is reported and left alone. The
# registration is another session's record of a tree it may still be reasoning
# about, so gc neither prunes it nor counts it reclaimed.
UNAVAILABLE_WORKTREE_REASON = (
    "git still registers this worktree but its directory is gone, so there is "
    "no commit or working tree to judge; it is reported and left in place, "
    "because removing its registration would discard another session's record"
)


# A registration whose directory still exists but cannot be read as a git
# working tree — a plain directory left where the tree was, or a damaged
# registration. It is reported with git's own reason and left in place for the
# same purpose as a vanished directory: the registration is another session's
# record of a tree it may still be reasoning about.
UNREADABLE_WORKTREE_REASON = (
    "git still registers this worktree and its directory exists, but it is not "
    "a git working tree, so there is no commit or status to judge; it is "
    "reported and left in place, because removing it would discard another "
    "session's record"
)


# A failure of this family is a defect in the sweep's own code rather than a
# refusal of the tree it happened on. Reported as an ordinary refusal it would
# read to the caller as gc declining a worktree, so it is re-raised with its
# traceback and names the line that is wrong.
PROGRAMMING_ERRORS = (TypeError, AttributeError, NameError)


def _gc_partial_report(
    repo_root: Path,
    integrated_into: str,
    apply: bool,
    removed: list[str],
    refused: list[str],
    worktrees: list[dict[str, Any]],
    failed_path: str,
) -> dict[str, Any]:
    """The report a sweep stopped mid-pass can still make.

    ``refused`` is separate from ``removed``: a tree whose removal was
    attempted and failed is neither gone nor still just an unreached row, and a
    caller must not have to infer which rows those were by walking the
    classifications.
    """
    return {
        "repo": str(repo_root),
        "integrated_into": integrated_into,
        "dry_run": not apply,
        "removed_worktrees": list(removed),
        "refused_worktrees": list(refused),
        "worktrees": list(worktrees),
        "failed_path": failed_path,
    }


# An index that records no ledger path cannot be tied to a checkout, so it is
# offered for removal only once no reader has opened it for this long. Seven
# days is well past any live reader's refresh cadence yet far short of the
# multi-month accumulation this sweep exists to reclaim.
LEDGER_INDEX_UNRECORDED_MAX_AGE_DAYS = 7


# A persisted memo is a cache of an expensive computation, re-derivable from the
# source it was computed from, so an entry no reader has rewritten for this long
# is offered for removal. Seven days matches the ledger index window: long past
# any live reader's reuse cadence, far short of the unbounded growth a reviewed
# plan edit adds with every new snapshot digest. A read never refreshes an
# entry, so an entry still in use is simply rewritten on its next miss.
PERSISTED_MEMO_MAX_AGE_DAYS = 7

# The kinds `metadata_index.persisted_memo` stores, each in its own directory
# under the config home's cache. The directory is named for the kind and the
# files it holds are `<digest>-v<version>.json`, written by
# `_persisted_cache_path`, so a sweep can find them without reading a file to
# learn what it is.
PERSISTED_MEMO_KINDS = (
    "metadata-index",
    "plan-review-coverage",
    "plan-review-snapshot-evidence",
)


def _persisted_memo_roots() -> list[Path]:
    """Return the cache directories the persisted-memo store writes into."""

    from reckon._store import _config_home

    cache = _config_home() / "cache"
    return [cache / kind for kind in PERSISTED_MEMO_KINDS]


def _expired_persisted_memos(*, apply: bool, now: datetime) -> list[dict[str, Any]]:
    """Offer persisted memos no reader has rewritten within the age window.

    The store holds one file per memo identity and nothing else removes them,
    so every plan edit whose review persists a new snapshot adds one. An entry
    is cache after all: its producers' source digests guard it, and a miss
    recomputes and rewrites it, so age is the only fact a sweep needs. A file a
    process currently holds is left alone, and so is one whose stat moved
    between the decision and the unlink.
    """

    cutoff = (
        now.timestamp() - timedelta(days=PERSISTED_MEMO_MAX_AGE_DAYS).total_seconds()
    )
    entries: list[dict[str, Any]] = []
    for root in _persisted_memo_roots():
        if not root.is_dir():
            continue
        holders = _scratch_process_holders(root)
        for path in sorted(root.glob("*-v*.json")):
            try:
                stat = path.stat()
                if not path.is_file() or stat.st_mtime >= cutoff:
                    continue
                entry = {"path": str(path), "size": stat.st_size, "removed": False}
                if apply and not holders.get(path.name) and path.stat() == stat:
                    # stdout carries the pass's JSON report; every cache sweep
                    # announces on stderr so that report stays parseable.
                    sys.stderr.write(
                        f"removing persisted memo {path} ({stat.st_size} bytes)\n"
                    )
                    sys.stderr.flush()
                    path.unlink()
                    entry["removed"] = True
                entries.append(entry)
            except FileNotFoundError:
                # Another sweep or an atomic publisher may move the file.
                continue
    return entries


# A run directory's size is measured while it still exists, because the size is
# reported at the moment it dies and there is no second chance to measure it.
# The walk is bounded so a pass on shared storage cannot be made to traverse a
# whole corpus to size one directory: the figure names the tree a pass
# reclaimed rather than a total a caller reconciles against.
RUN_DIRECTORY_SIZE_LIMIT = 200_000

# The window a finished run's directory is kept after the same pass decides
# nothing can still need it, written in the duration form the node parser
# already reads — an integer and a unit letter. The ``gc`` namespace is declared
# on the schema, but the shipped defaults layer carries no ``gc`` block, so a
# resolved config that never set the key falls back to the constant here.
RUN_DIRECTORY_GRACE_KEY = "directory_grace"
DEFAULT_RUN_DIRECTORY_GRACE = "24h"


def _live_review_targets() -> set[str]:
    """Run ids a live review run names as the run it reviews.

    A review of a finished run is a run of its own with its own pointer, so a
    reviewed run whose own pointer is long gone still needs its directory while
    that review is in flight. Each live pointer is resolved through the node-id
    resolver dispatch uses, which names a reviewed run only for a review and
    returns empty for anything else. A pointer the resolver cannot read is
    skipped rather than guessed at — an unreadable pointer is no evidence that a
    review is absent.
    """
    from reckon.crew.recovery_review_delivery import _resolved_reviewed_run_id

    targets: set[str] = set()
    for pointer in list_live():
        try:
            reviewed = _resolved_reviewed_run_id(
                pointer, str(pointer.get("project") or "")
            )
        except Exception:  # noqa: BLE001 — an unreadable pointer is not a review
            reviewed = ""
        if reviewed:
            targets.add(reviewed)
    return targets


def _committed_review_exists(project: str, run_id: str, repo: Path) -> bool:
    """Whether a complete review of one run is on the committed store.

    A review's durable copy is the committed record beside the ledger rather
    than the staging copy the reviewer wrote into the run's own directory, so a
    run whose review has landed there no longer needs its directory to keep that
    review. The committed store is read through the same reader promotion uses
    to decide whether a round is already filed, so the two agree on what a
    committed review is: a head carried complete with its revision. A stored
    record naming only one half of the pair contributes no head and is a partial
    record rather than a review.
    """
    from reckon.crew.promotion_checks import _committed_review_rounds

    _, heads = _committed_review_rounds(project, run_id, repo)
    return bool(heads)


def _stored_reviewer_result_exists(
    project: str,
    run_id: str,
    repo: Path,
    committed_paths: dict[Path, dict[str, list[Path]]] | None = None,
) -> bool:
    """Find a readable result produced by this reviewer outside its run directory."""
    from reckon.crew import review, review_records

    def belongs_to_reviewer(body: Any) -> bool:
        return (
            isinstance(body, Mapping)
            and body.get("review_run_id") == run_id
            and isinstance(body.get("status"), str)
            and review.names_a_review_subject(body)
            and review.carries_review_material(body)
            and review.review_status_refusal(body) is None
        )

    try:
        staged = review_records.record_for_review_run(project, run_id)
        if staged is not None and belongs_to_reviewer(staged[1]):
            return True
    except (OSError, ValueError, TypeError):
        pass
    root = review.committed_review_root(project, root=repo)
    if root is None:
        return False
    # Cache only locations for this pass; re-read selected bytes before removal.
    paths = committed_paths if committed_paths is not None else {}
    if root not in paths:
        paths[root] = review_records.committed_record_paths_by_review_run(
            project, root=repo
        )
    for path in paths[root].get(run_id, ()):
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
            if belongs_to_reviewer(body):
                return True
        except (OSError, ValueError, TypeError):
            continue
    return False


def _run_directory_retention_report(
    directory: Path,
    record: Mapping[str, Any],
    *,
    project: str,
    repo_root: Path,
    cutoff: datetime,
    live_review_targets: set[str],
    review_result_paths: dict[Path, dict[str, list[Path]]] | None = None,
) -> dict[str, Any] | None:
    """Classify one ledgered run directory under the retention rule.

    ``None`` means the pass has nothing to say about this directory — it is
    neither offered for removal nor withheld. A ``withheld`` row names the
    reason a reader needs to see why a directory older than the window is still
    there; a ``prune`` row is a directory nothing can still need whose grace
    window has passed. Stated once so the hourly sweep and
    :func:`garbage_collect` classify a directory identically.
    """
    from reckon.crew.dispatch_launch import tree_size_bytes
    from reckon.crew.recovery_review_delivery import _is_review_run

    run_id = directory.name
    # A review in flight is a run of its own that names this run as its subject;
    # the reviewed run's own pointer is already gone, so a live-pointer test
    # cannot see it.
    if run_id in live_review_targets:
        return None
    # Reviewers owe their own stored result, rather than a review of themselves.
    # Other runs keep their stream and diff while their tier requires a review
    # whose committed record is still missing.
    tier = str(record.get("review_tier") or "").strip().lower()
    # A ledger stores the node id where a dispatch pointer stores a node object.
    node = record.get("node")
    identity = {**record, "node": node if isinstance(node, Mapping) else {"id": node}}
    reviewer = _is_review_run(identity)
    if reviewer and not _stored_reviewer_result_exists(
        project, run_id, repo_root, review_result_paths
    ):
        return {
            "run_id": run_id,
            "path": str(directory),
            "action": "withheld",
            "removed": False,
            "withheld": "missing-review-result",
            "reason": (
                "the review record produced by this reviewer is missing or "
                "unreadable in the staging and committed stores; its directory "
                "stays until its own result is stored"
            ),
        }
    if (
        tier
        and not reviewer
        and tier != review_tiers.NONE
        and not _committed_review_exists(project, run_id, repo_root)
    ):
        return {
            "run_id": run_id,
            "path": str(directory),
            "action": "withheld",
            "removed": False,
            "withheld": "review-owed",
            "reason": (
                "a review of this run is required and its "
                "committed record is not yet stored, so the "
                "directory still holds the evidence the review "
                "reads; it stays until the review lands"
            ),
            "review_tier": tier,
        }
    modified = datetime.fromtimestamp(directory.stat().st_mtime, tz=timezone.utc)
    if modified > cutoff:
        return None
    figure_status = {
        field: _figure_retention(record, field) for field in STREAM_DERIVED_FIELDS
    }
    missing = tuple(
        field for field, state in figure_status.items() if state == "missing"
    )
    absent = tuple(
        field for field, state in figure_status.items() if state == "explicitly-absent"
    )
    if missing:
        return {
            "run_id": run_id,
            "path": str(directory),
            "action": "withheld",
            "removed": False,
            "withheld": "missing-derived-figure",
            "reason": (
                "the run is past its retention window but the figures "
                "derived from its stream were never recorded; their "
                "keys are absent from the ledger row, so the derivation "
                "has not run and reaping would destroy the only copy of "
                + ", ".join(missing)
            ),
            "missing_figures": list(missing),
            "figure_status": figure_status,
        }
    return {
        "run_id": run_id,
        "path": str(directory),
        "action": "prune",
        "removed": False,
        "bytes": tree_size_bytes(directory, limit=RUN_DIRECTORY_SIZE_LIMIT),
        "explicitly_absent_figures": list(absent),
        "figure_status": figure_status,
    }


def _run_directory_grace_seconds(project: str | None, repo_root: Path) -> int:
    """The configured grace window for a finished run's directory, in seconds.

    Read from the resolved flight config's ``gc`` namespace, resolved with the
    checkout being swept so a project layer's override is read from that
    checkout rather than from wherever the pass happens to run. A config the
    resolver cannot read, one declaring no such key, or one holding a value in
    no duration form all fall back to the shipped default: a malformed window is
    no reason to remove a directory sooner than the default allows, nor to fail
    a hand-assembled config's sweep.
    """
    from reckon import flight
    from reckon.crew.node import CrewError, parse_duration

    try:
        config = flight.resolve(project, checkout_path=repo_root).config
    except Exception:  # noqa: BLE001 — an unreadable config falls back to default
        config = None
    gc_config = (config or {}).get(flight.GC_KEY)
    value = (
        gc_config.get(RUN_DIRECTORY_GRACE_KEY, DEFAULT_RUN_DIRECTORY_GRACE)
        if isinstance(gc_config, Mapping)
        else DEFAULT_RUN_DIRECTORY_GRACE
    )
    try:
        return parse_duration(str(value))
    except CrewError:
        return parse_duration(DEFAULT_RUN_DIRECTORY_GRACE)


def _ledger_cache_roots() -> list[Path]:
    """Include the cache used by readers fenced out of the configured home."""
    from reckon import _store
    from reckon import ledger as ledger_module

    roots = {
        _store.cache_root("pick-input").resolve(),
        ledger_module._index_directory().resolve(),
    }
    if not os.environ.get(
        "RECKON_PICK_CACHE"
    ) and _store._config_home() == _store._config_home({}):
        roots.add(ledger_module._default_cache_root().resolve())
    return sorted(roots)


def _orphan_ledger_indexes(
    *,
    apply: bool,
    now: datetime | None,
    report_removals: bool = False,
    project: str | None = None,
    repo: Path | None = None,
) -> list[dict[str, Any]]:
    """Offer missing-source ledger caches and aged caches carrying no source.

    Every index records its canonical ledger path. A missing source is an
    orphan; an unrecorded index gets the grace window so an unfinished build
    is left alone. Open descriptors and SQLite write locks protect live users.

    With ``project`` named the sweep reclaims only indexes recorded against
    that project's own ledger, the path its registered mount resolves to. An
    index belonging to another project, or to none the sweep can name, is
    reported as kept, naming its project or ``unknown``, and is never removed.
    """
    from reckon import ledger as ledger_module

    current = now or datetime.now(tz=UTC)
    stale_before = current - timedelta(days=LEDGER_INDEX_UNRECORDED_MAX_AGE_DAYS)
    ledger_projects: dict[Path, str] = {}
    if repo is not None:
        ledger_projects = _project_ledger_paths(repo)
    if project is not None and repo is not None:
        with contextlib.suppress(ledger_module.LedgerError, OSError, ValueError):
            ledger_projects.setdefault(
                ledger_module.ledger_path(project, root=repo).resolve(), project
            )
    entries: list[dict[str, Any]] = []
    for root in _ledger_cache_roots():
        if not root.is_dir():
            continue
        holders = _scratch_process_holders(root)
        for index in sorted(root.glob("ledger-*.sqlite")):
            if not index.is_file():
                continue
            try:
                recorded = ledger_module.recorded_ledger_path(index)
                stat = index.stat()
                if recorded is not None:
                    source = Path(recorded)
                    if source.exists() or (source.parent / "runs").is_dir():
                        continue
                    reason = "recorded-checkout-gone"
                else:
                    if datetime.fromtimestamp(stat.st_mtime, tz=UTC) > stale_before:
                        continue
                    reason = "unrecorded-stale"
                attributed = ""
                if recorded is not None:
                    try:
                        attributed = ledger_projects.get(Path(recorded).resolve(), "")
                    except OSError:
                        attributed = ""
                entry = {
                    "path": str(index),
                    "size": stat.st_size,
                    "recorded_ledger_path": recorded,
                    "project": attributed or "unknown",
                    "reason": reason,
                    "action": "prune",
                    "removed": False,
                }
                if project is not None and attributed != project:
                    entry["action"] = "keep"
                    entry["kept"] = (
                        f"belongs to project {attributed!r}"
                        if attributed
                        else "belongs to no project the sweep can name"
                    ) + f", and this pass reclaims only project {project!r}"
                    entries.append(entry)
                    continue
                if (
                    apply
                    and not holders.get(index.name)
                    and not _ledger_index_locked(index)
                    and index.stat() == stat
                ):
                    if report_removals:
                        sys.stderr.write(
                            f"removing ledger cache {index} ({stat.st_size} bytes)\n"
                        )
                        sys.stderr.flush()
                    index.unlink()
                    entry["removed"] = True
                entries.append(entry)
            except FileNotFoundError:
                # Another sweep or an atomic publisher may move the file.
                continue
    return entries


PICKER_VIEW_MAX_AGE_DAYS = 7


def _expired_picker_views(*, apply: bool, now: datetime) -> list[dict[str, Any]]:
    """Offer only aged picker budget views, retaining files a process holds."""
    cutoff = now.timestamp() - timedelta(days=PICKER_VIEW_MAX_AGE_DAYS).total_seconds()
    entries: list[dict[str, Any]] = []
    for root in _ledger_cache_roots():
        if not root.is_dir():
            continue
        holders = _scratch_process_holders(root)
        for path in sorted(root.glob("picker-budget-view-*.json")):
            try:
                stat = path.stat()
                if not path.is_file() or stat.st_mtime >= cutoff:
                    continue
                entry = {"path": str(path), "size": stat.st_size, "removed": False}
                if apply and not holders.get(path.name) and path.stat() == stat:
                    sys.stderr.write(
                        f"removing picker view {path} ({stat.st_size} bytes)\n"
                    )
                    sys.stderr.flush()
                    path.unlink()
                    entry["removed"] = True
                entries.append(entry)
            except FileNotFoundError:
                continue
    return entries


# Identity files a dispatch publishes beside its node claims are named for the
# pid that wrote them, so a sweep judges one from the file and the kernel: the
# pid is running, and the process now wearing it began before the file was
# written. Anything else is a file whose execution has gone.
_EXEC_IDENTITY_NAME = re.compile(r"^exec-(\d+)\.identity$")

# Clock granularity between the kernel's process start time and a file's
# modification time, which are sampled from different clocks.
_EXEC_IDENTITY_CLOCK_SLACK_SECONDS = 2.0

# How long an identity file published by another host is kept. A pid is
# meaningful only on the node that issued it, while the claims directory sits
# under a crew home every node shares, so this kernel cannot find a foreign
# holder gone and must not remove its file on local evidence. The bound is the
# age past which no claim-holding execution survives: the only process that
# publishes one is a dispatch composing a launch, and the admission pass
# releases a launch that outlives its span. A file older than a day therefore
# names a holder that has gone, whatever host wrote it.
EXEC_IDENTITY_FOREIGN_HOST_MAX_AGE_SECONDS = 24 * 60 * 60.0


def _process_start_epoch(pid: int) -> float | None:
    """When the process now wearing ``pid`` began, in epoch seconds."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        uptime = float(Path("/proc/uptime").read_text().split()[0])
        ticks = os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None
    # The comm field is parenthesised and may contain spaces, so the fields
    # begin after its closing parenthesis; the second of them is ``state``.
    fields = stat[stat.rfind(")") + 2 :].split()
    if len(fields) <= 19:
        return None
    try:
        started = float(fields[19]) / ticks
    except (TypeError, ValueError):
        return None
    return time.time() - uptime + started


def _execution_is_live(pid: int, path: Path) -> bool:
    """Whether the process now wearing ``pid`` is the execution that wrote it."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OverflowError):
        return True
    started = _process_start_epoch(pid)
    if started is None:
        return True
    try:
        written = path.stat().st_mtime
    except OSError:
        return False
    return written >= started - _EXEC_IDENTITY_CLOCK_SLACK_SECONDS


def _foreign_identity_is_kept(path: Path) -> bool:
    """Whether an identity file another host published is inside the age bound.

    A file whose age cannot be read is kept: the sweep removes what it can
    show is dead, and a stat that fails shows nothing.
    """
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return True
    return age < EXEC_IDENTITY_FOREIGN_HOST_MAX_AGE_SECONDS


def sweep_exec_identities(*, apply: bool) -> dict[str, Any]:
    """Remove execution identity files of processes that are no longer running.

    Every identity file names the pid that published it and the host it was
    published from. On the host that published a file, one belongs to a live
    execution only while its pid is running and is still the process that
    wrote it; a pid the kernel has freed, or one now worn by a later process,
    leaves a file that no claim can be judged against and that nothing else
    removes. A file published by another host cannot be judged here at all —
    its pid belongs to that host's kernel — so it is kept until it is older
    than any claim-holding execution lives. Each removal is printed, so a
    sweep can be read without opening the directory afterwards.
    """
    from reckon.crew.dispatch_claims import (
        NODE_DISPATCH_CLAIM_DIRECTORY,
        read_exec_identity,
    )
    from reckon.crew.runs import crew_home

    directory = crew_home() / NODE_DISPATCH_CLAIM_DIRECTORY
    report: dict[str, Any] = {
        "directory": str(directory),
        "applied": apply,
        "removed": [],
        "kept": [],
    }
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return report
    for path in entries:
        match = _EXEC_IDENTITY_NAME.match(path.name)
        if match is None:
            continue
        pid = int(match.group(1))
        identity = read_exec_identity(path)
        host = None if identity is None else identity[0]
        if host is not None and host != socket.gethostname():
            if _foreign_identity_is_kept(path):
                report["kept"].append(str(path))
                continue
            sys.stderr.write(
                f"removing identity file {path} (published by host {host!r}, "
                f"older than {EXEC_IDENTITY_FOREIGN_HOST_MAX_AGE_SECONDS:.0f}s)\n"
            )
            if apply:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
            report["removed"].append({"path": str(path), "pid": pid, "host": host})
            continue
        if _execution_is_live(pid, path):
            report["kept"].append(str(path))
            continue
        sys.stderr.write(
            f"removing identity file {path} (pid {pid} is not that process)\n"
        )
        if apply:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
        report["removed"].append({"path": str(path), "pid": pid})
    sys.stderr.flush()
    return report


def _report_store_summary(
    rows: Sequence[Mapping[str, Any]],
    skipped: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Totals over every report item a pass walked, plus the projects it could not.

    A verdict row carries the item's size and state, so the store's figures are
    summed from the same rows a reader can check one item at a time. ``items``
    and ``bytes`` count what lives in the home store, following a moved item's
    link to its target, which is what the item is for retention. ``home_bytes``
    excludes moved items, so the space the store itself occupies in home is
    stated separately from the material it only points at. A project the pass
    could not judge is reported under ``skipped`` rather than dropped, because
    a total that silently leaves a project out is read as a whole one.
    """
    totals: dict[str, Any] = {
        "items": 0,
        "bytes": 0,
        "home_bytes": 0,
        "kept": 0,
        "expiring": 0,
        "expiring_bytes": 0,
        "already_gone": 0,
        "projects": {},
    }
    by_project: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = str(row.get("project") or "")
        bucket = by_project.setdefault(
            name,
            {
                "items": 0,
                "bytes": 0,
                "home_bytes": 0,
                "kept": 0,
                "expiring": 0,
                "expiring_bytes": 0,
                "already_gone": 0,
            },
        )
        size = int(row.get("size") or 0)
        moved = Path(str(row.get("path") or "")).is_symlink()
        verdict = str(row.get("verdict") or "")
        for target in (totals, bucket):
            target["items"] += 1
            target["bytes"] += size
            if not moved:
                target["home_bytes"] += size
        if verdict == "expiring":
            for target in (totals, bucket):
                target["expiring"] += 1
                target["expiring_bytes"] += size
        elif verdict == "already-gone":
            for target in (totals, bucket):
                target["already_gone"] += 1
        else:
            for target in (totals, bucket):
                target["kept"] += 1
    totals["projects"] = by_project
    totals["skipped"] = [dict(row) for row in skipped]
    totals["skipped_items"] = sum(int(row.get("items") or 0) for row in skipped)
    totals["skipped_bytes"] = sum(int(row.get("bytes") or 0) for row in skipped)
    return totals


def garbage_collect(
    *,
    repo: str | Path,
    project: str | None = None,
    integrated_into: str = "HEAD",
    retention_days: int = 30,
    apply: bool = False,
    pin_unique_commits: bool = False,
    now: datetime | None = None,
    run_id: str | None = None,
    staging_roots: Mapping[str, str | Path] | None = None,
) -> dict[str, Any]:
    """Inspect or remove disposable workspaces and promoted transient state.

    ``pin_unique_commits`` releases a worktree — dirty, or clean with an
    unreachable head — whose commits have no patch-equivalent on the integration
    head by first pinning those commits into an archive ref under
    ``refs/reckon/archive/``; without it such a tree is kept, as before.
    ``run_id`` confines the pass to that run's own tree and to that run's
    pointer and run directory, so clearing one held tree can never reach a
    peer's; a recorded tree that is gone or no longer registered is reported as
    already removed rather than refused. ``staging_roots`` supplies a project's
    staging root for this pass instead of the one its flight config declares,
    so a one-off measurement can judge moved folders before that project's
    declaration is deployed.
    """
    if retention_days < 0:
        raise CrewError("retention days cannot be negative")
    repo_root = Path(repo).resolve()
    from reckon.crew.recovery import _resolve_commit
    from reckon.crew.terminal_cleanup import sweep_ended_runs

    if not _resolve_commit(repo_root, integrated_into):
        raise CrewError(f"integration revision {integrated_into!r} is not a commit")
    ended_cleanup = sweep_ended_runs(repo=repo_root) if apply and run_id is None else []
    confined_to: Path | None = None
    already_removed_run = ""
    already_removed_worktree = ""
    if run_id:
        confined_to = _run_worktree_path(repo_root, project, run_id)
        registered = {
            path.resolve()
            for path in _registered_worktrees(repo_root)
            if path != repo_root
        }
        if confined_to not in registered:
            # The run's recorded tree is no longer a worktree this repository
            # registers: an earlier release already took it. That is the state a
            # caller reaches after pinning the tree's commits and removing it by
            # hand, and it is the ordinary end of the run's life rather than a
            # refusal, so nothing is confined here, the run's remaining leftovers
            # are still cleared below, and the tree is reported as already removed.
            already_removed_run = run_id
            already_removed_worktree = str(confined_to)
            confined_to = None
    worktrees: list[dict[str, Any]] = []
    removed: list[str] = []
    refused: list[str] = []
    withheld: list[dict[str, Any]] = []
    residue_report: list[dict[str, Any]] = []
    trash_rows: list[dict[str, Any]] = []
    # Trash this pass moved a tree into itself. Its own copy deletion may have
    # failed, and the run whose tree it is stays the owner of that leftover even
    # when the run's id is not the label the copy carries.
    owned_trash: set[Path] = set()
    failed_path = ""
    try:
        roots = _workspace_roots(repo_root)
        runs_root = runs_dir()
        # A worktree any live pointer names is live-referenced, whatever phase,
        # process liveness or integration state that pointer carries: only
        # promotion or discard, which remove the pointer, release the tree.
        claims = _live_pointer_worktrees()
        shadow_records = _shadow_worktree_records(repo_root, project)
        ledger_records = _ledgered_records(repo_root, project)
        # The managed set is the workspace registry; a tree the promotion boundary
        # already walks must be one gc sees too, and that includes registered
        # worktrees a worker created under a run directory.
        candidates = [
            path
            for path in _registered_worktrees(repo_root)
            if path != repo_root
            and (
                any(path.is_relative_to(root) for root in roots)
                or path.is_relative_to(runs_root)
            )
            and (not run_id or path.resolve() == confined_to)
        ]
        worktrees = []
        for path in sorted(candidates):
            failed_path = str(path)
            worktrees.append(
                _inspect_workspace(
                    repo_root,
                    path,
                    integrated_into,
                    claims.get(path.resolve(), ()),
                    shadow_records.get(path.resolve()),
                    raise_on_unavailable=False,
                    release_residue=True,
                )
            )
        # Extractions carry no git directory, so the worktree registry never sees
        # them; they are reported beside the registry rows under their own kind.
        for path in _run_directory_extractions(runs_root, run_id):
            failed_path = str(path)
            worktrees.append(_extraction_report(path))
        if apply:
            for item in worktrees:
                if item["classification"] not in RECLAIMABLE_CLASSES:
                    # An explicit pin is the one thing that reclaims an
                    # otherwise-withheld dirty row; the branch below releases it.
                    pin_reclaims = _pinnable_unique_commits(item, pin_unique_commits)
                    if not pin_reclaims:
                        continue
                path = Path(item["path"])
                failed_path = str(path)
                try:
                    current_claims = _live_pointer_worktrees().get(path.resolve(), [])
                    if current_claims:
                        item["classification"] = "live-referenced"
                        item["claimed_by_live_runs"] = sorted(current_claims)
                        continue
                    release: dict[str, Any] | None = None
                    if item["classification"] == "dirty-integrated":
                        current = _inspect_workspace(
                            repo_root,
                            path,
                            integrated_into,
                            (),
                            raise_on_unavailable=False,
                            release_residue=True,
                        )
                        if (
                            current["classification"] != "dirty-integrated"
                            or current["head"] != item["head"]
                        ):
                            item.update(current)
                            continue
                        saved = _save_and_release_worktree(
                            repo_root,
                            path,
                            integrated_into,
                            _residue_run_record(path, ledger_records),
                        )
                        item.update(saved)
                        if "unique" in saved["residue_classes"].values():
                            residue_report.append({"worktree": str(path), **saved})
                    elif item["classification"] == "dirty":
                        # Pinning was requested for this row: re-read it against
                        # the live tree, then keep its commits in an archive ref
                        # before the residue-preserving release clears the tree.
                        current = _inspect_workspace(
                            repo_root,
                            path,
                            integrated_into,
                            (),
                            raise_on_unavailable=False,
                            release_residue=True,
                        )
                        if (
                            current["classification"] != "dirty"
                            or current["head"] != item["head"]
                        ):
                            item.update(current)
                            continue
                        archive_ref = f"{ARCHIVE_REF_PREFIX}{path.name}"
                        saved = _save_and_release_worktree(
                            repo_root,
                            path,
                            integrated_into,
                            _residue_run_record(path, ledger_records),
                            archive_ref=archive_ref,
                        )
                        item.update(saved)
                        if "unique" in saved["residue_classes"].values():
                            residue_report.append({"worktree": str(path), **saved})
                    elif item["classification"] == "unintegrated":
                        # A clean, unreachable tree carrying commits with no
                        # patch-equivalent on the integration head. There is no
                        # residue to save, so the pin alone keeps them and the
                        # tree is then released whole. Re-read it first, as the
                        # dirty branch does, so a head that moved since the
                        # classification is not released on a stale reading.
                        current = _inspect_workspace(
                            repo_root,
                            path,
                            integrated_into,
                            (),
                            raise_on_unavailable=False,
                            release_residue=True,
                        )
                        if (
                            current["classification"] != "unintegrated"
                            or current["head"] != item["head"]
                        ):
                            item.update(current)
                            continue
                        archive_ref = f"{ARCHIVE_REF_PREFIX}{path.name}"
                        _pin_archived_commits(repo_root, archive_ref, item["head"])
                        item["archive_ref"] = archive_ref
                        release = _release_worktree_whole(repo_root, path)
                    elif item["classification"] == "disposable":
                        shadow_record = shadow_records.get(path.resolve())
                        if shadow_record is None or not _shadow_patch_retained(
                            shadow_record
                        ):
                            item["classification"] = "unintegrated"
                            continue
                        release = _release_worktree_whole(repo_root, path)
                    elif _git(
                        path, "status", "--porcelain", "--untracked-files=all"
                    ).stdout.strip():
                        saved = _save_and_release_worktree(
                            repo_root,
                            path,
                            integrated_into,
                            _residue_run_record(path, ledger_records),
                        )
                        item.update(saved)
                        if "unique" in saved["residue_classes"].values():
                            residue_report.append({"worktree": str(path), **saved})
                    else:
                        release = _release_worktree_whole(repo_root, path)
                    if release is not None and release.get("trash"):
                        owned_trash.add(Path(str(release["trash"])))
                    if release is not None and not release.get("released", True):
                        # The helper moved nothing: this tree is not one it may
                        # take. A withheld release is reported as withheld with
                        # its reason, never as a removal that happened.
                        item["worktree_withheld"] = release["withheld"]
                        withheld.append(
                            {"worktree": str(path), "reason": release["withheld"]}
                        )
                    else:
                        removed.append(str(path))
                except Exception:
                    if path.is_dir():
                        # A removal this pass attempted and did not complete:
                        # the tree is neither removed nor an unreached row, so
                        # it is recorded in its own list before the failure
                        # propagates.
                        refused.append(str(path))
                        raise
                    # The directory vanished between classification and this
                    # action — a peer's release, typically. Nothing was pinned,
                    # saved or removed, so the row is reported as gone before
                    # action and the sweep carries on to the remaining trees.
                    # An action that fails while the directory is still there
                    # stays a refused row and a stopped sweep, as above.
                    item.update(
                        _inspect_workspace(
                            repo_root,
                            path,
                            integrated_into,
                            (),
                            raise_on_unavailable=False,
                        )
                    )
                    item["gone_before_action"] = True
                    item["detail"] = (
                        "gone before action: the directory was removed between "
                        "this pass's classification and its action, so no "
                        "commit was pinned, no residue saved and nothing was "
                        "removed"
                    )
            # No blanket `worktree prune` after the pass: each removal above already
            # deregisters its own tree, while a prune would also drop the
            # registration of a tree whose directory vanished outside git — exactly
            # the another-session record this pass reports and leaves in place.

        # Trash left by a release whose deletion step did not finish is swept
        # here: the trees it holds were moved off their registered paths and
        # deregistered before the copy was written, so removing it can never
        # strand a registered tree. Each one removed is printed by name. A
        # pass scoped to one run takes only the trash that run left behind —
        # its run label, the label of its own recorded tree, or a copy this
        # same pass moved aside — because a destructive command named for one
        # run must never reach a peer's leftovers.
        trash_rows = _sweep_worktree_trash(
            repo_root,
            apply=apply,
            labels=_trash_scope_labels(run_id, confined_to),
            owned=owned_trash,
        )

        ledgered_records = {
            str(record.get("run_id") or ""): record
            for record in _ledgered_records(repo_root, project)
            if record.get("run_id")
        }
        ledgered = set(ledgered_records)
        pointer_reports: list[dict[str, Any]] = []
        for record in list_live():
            record_run_id = str(record.get("run_id") or "")
            if run_id and record_run_id != run_id:
                continue
            if (
                record_run_id not in ledgered
                or record_process_alive(record) is not False
            ):
                continue
            report = {"run_id": record_run_id, "action": "reap", "removed": False}
            if apply:
                with _pointer_lock(record_run_id):
                    current = read_pointer(record_run_id)
                    if (
                        record_run_id in ledgered
                        and record_process_alive(current) is False
                    ):
                        pointer_path(record_run_id).unlink()
                        report["removed"] = True
            pointer_reports.append(report)

        # A finished run's directory is retired on the test below rather than on
        # raw age: it is kept while something can still need it, and once
        # nothing can it is held for the configured grace window so a reader
        # holding a path to it does not lose it mid-read. The raw reports, the
        # locks and the unledgered directories this same pass sweeps keep their
        # own day-count windows.
        run_directory_cutoff = (now or datetime.now(tz=timezone.utc)) - timedelta(
            seconds=_run_directory_grace_seconds(project, repo_root)
        )
        live_ids = {str(record.get("run_id") or "") for record in list_live()}
        live_review_targets = _live_review_targets()
        review_result_paths: dict[Path, dict[str, list[Path]]] = {}
        run_reports: list[dict[str, Any]] = []
        run_file_reports: list[dict[str, Any]] = []
        from reckon.crew.fleet_supervisor import bound_run_files, run_file_limit_bytes

        run_file_limit = run_file_limit_bytes(repo_root, project)
        if runs_root.is_dir():
            for directory in sorted(
                path for path in runs_root.iterdir() if path.is_dir()
            ):
                if run_id and directory.name != run_id:
                    continue
                # A live pointer or a queued entry is one run still in flight or
                # waiting to launch, so its directory is needed outright.
                if directory.name not in ledgered or directory.name in live_ids:
                    continue
                record = ledgered_records.get(directory.name, {})
                run_file_reports.extend(
                    bound_run_files(
                        directory, record, limit_bytes=run_file_limit, apply=apply
                    )
                )
                report = _run_directory_retention_report(
                    directory,
                    record,
                    project=str(record.get("project") or project or ""),
                    repo_root=repo_root,
                    cutoff=run_directory_cutoff,
                    live_review_targets=live_review_targets,
                    review_result_paths=review_result_paths,
                )
                if report is None:
                    continue
                if report["action"] == "prune" and apply:
                    if any(
                        str(record.get("run_id") or "") == directory.name
                        for record in list_live()
                    ):
                        continue
                    # The path and the size are printed before the removal, so
                    # the operator sees what a pass took even when the report
                    # that follows is filtered or lost.
                    print(
                        f"removing run directory {directory} ({report['bytes']} bytes)"
                    )
                    shutil.rmtree(directory)
                    report["removed"] = True
                run_reports.append(report)
        report_item_verdicts: list[dict[str, Any]] = []
        report_store_skipped: list[dict[str, Any]] = []
        report_tree_rows = _plan_review_raw_reports(
            repo_root=repo_root,
            project=project,
            run_id=run_id,
            apply=apply,
            now=now,
            live_ids=live_ids,
        ) + _run_report_trees(
            repo_root=repo_root,
            project=project,
            apply=apply,
            now=now,
            run_id=run_id,
            live_ids=live_ids,
            ledgered=ledgered,
            retention_days=retention_days,
            verdict_rows=report_item_verdicts,
            skipped_projects=report_store_skipped,
            staging_roots=staging_roots,
        )
        raw_report_reports = [
            row for row in report_tree_rows if row["family"] == "plan-review"
        ]
        lock_reports = _stale_run_locks(
            apply=apply,
            now=now,
            run_id=run_id,
            live_ids=live_ids,
            ledgered=ledgered,
            retention_days=retention_days,
        )
        run_lock_reports: list[dict[str, Any]] = []
        if already_removed_run and already_removed_run not in live_ids:
            # An already-removed run's tree is gone, so its lock is cleared
            # regardless of age: the retention window judges a lock left behind
            # by a swept tree, and there is none to judge. It is dropped from
            # the age-based list so the run's lock is reported once.
            run_lock_reports = [_clear_run_lock(run_id, apply=apply)]
            lock_reports = [row for row in lock_reports if row["run_id"] != run_id]
        unledgered_run_reports = _unledgered_run_directories(
            apply=apply,
            now=now,
            run_id=run_id,
            live_ids=live_ids,
            ledgered=ledgered,
            retention_days=retention_days,
            project=project,
            repo=repo_root,
        )
        # The ledger index cache is global, keyed by checkout rather than by
        # run, so a pass confined to one run's artifacts does not reach it.
        ledger_index_reports = (
            _orphan_ledger_indexes(
                apply=apply, now=now, project=project, repo=repo_root
            )
            if run_id is None
            else []
        )
        persisted_memo_reports = (
            _expired_persisted_memos(apply=apply, now=now or datetime.now(tz=UTC))
            if run_id is None
            else []
        )
        # The crew home's retired watch state — per-project event logs, follower
        # leases, seat locks, registration temporaries and the old reload-tree
        # directory — belongs to no run, so a pass confined to one run leaves it
        # alone. It is the one sweep whose dry run is the operator's preview of a
        # removal the live home needs once the station has taken over.
        from reckon.crew.event_log_retirement import sweep_retired_event_state

        event_log_retirement = (
            sweep_retired_event_state(apply=apply, now=now) if run_id is None else None
        )
    except PROGRAMMING_ERRORS:
        # Re-raised untouched: the traceback names the defective line, where a
        # refusal would have named only the tree the defect happened to hit.
        raise
    except Exception as exc:
        raise GcSweepError(
            str(exc),
            _gc_partial_report(
                repo_root,
                integrated_into,
                apply,
                removed,
                refused,
                worktrees,
                failed_path,
            ),
        ) from exc

    # `--apply` removes the integrated and the disposable, so a report whose
    # headline figure is `disposable` says 0 while it would in fact reclaim
    # dozens. A caller reading that concludes nothing is reclaimable and the
    # accumulation grows — measured at 46 worktrees in one project, 40 of them
    # integrated. So every row states whether it would be reclaimed, and a row
    # that would not says which condition holds it back.
    for item in worktrees:
        classification = str(item["classification"])
        item["reclaimable"] = classification in RECLAIMABLE_CLASSES or (
            _pinnable_unique_commits(item, pin_unique_commits)
        )
        if not item["reclaimable"]:
            if classification == "extraction":
                item["withheld"] = RUN_DIRECTORY_EXTRACTION_REASON
            elif classification == "unavailable":
                item["withheld"] = (
                    UNREADABLE_WORKTREE_REASON
                    if item.get("unavailable_state") == "unreadable"
                    else UNAVAILABLE_WORKTREE_REASON
                )
            else:
                item["withheld"] = WITHHELD_REASONS.get(
                    classification, "unrecognised classification"
                )

    counts = {
        name: sum(item["classification"] == name for item in worktrees)
        for name in (
            "integrated",
            "disposable",
            "dirty",
            "dirty-integrated",
            "unintegrated",
            "live-referenced",
        )
    }
    counts["reclaimable"] = sum(bool(item["reclaimable"]) for item in worktrees)
    ledgers = sorted(
        {
            str(ledger.ledger_path(name, root=repo_root))
            for name in _gc_projects(repo_root, project)
        }
    )
    # The withholding count is a payload number, not only printed text: a
    # corpus that stops shrinking is legible to a caller that never renders
    # prose, and the dry-run/apply split reads the same either way. Beside it
    # sits the number a reaper would now reclaim that the pre-existing rule
    # withheld forever — directories whose figures were derived and recorded as
    # explicitly absent, because the stream those figures would come from is
    # already gone — so the difference this makes is stated rather than
    # inferred by a reader.
    run_directories_withheld = sum(
        1 for item in run_reports if item.get("action") == "withheld"
    )
    run_directories_reaped_with_explicitly_absent_figures = sum(
        1
        for item in run_reports
        if item.get("action") == "prune" and item.get("explicitly_absent_figures")
    )
    return {
        "dry_run": not apply,
        "repo": str(repo_root),
        "ledger": ledgers,
        "integrated_into": integrated_into,
        "counts": counts,
        "worktrees": worktrees,
        "removed_worktrees": removed,
        "withheld_worktrees": withheld,
        "residue_report": residue_report,
        "worktree_trash": trash_rows,
        "worktree_trash_removed": sum(1 for item in trash_rows if item.get("removed")),
        "pointers": pointer_reports,
        "run_directories": run_reports,
        "run_files": run_file_reports,
        "run_directories_withheld": run_directories_withheld,
        "run_directories_reaped_with_explicitly_absent_figures": (
            run_directories_reaped_with_explicitly_absent_figures
        ),
        "plan_review_raw_reports": raw_report_reports,
        "plan_review_raw_reports_pruned": sum(
            1 for item in raw_report_reports if item["action"] == "prune"
        ),
        "plan_review_raw_reports_withheld": sum(
            1 for item in raw_report_reports if item["action"] == "withheld"
        ),
        "report_trees": report_tree_rows,
        "report_trees_removed": sum(
            1 for item in report_tree_rows if item.get("removed")
        ),
        "report_items": report_item_verdicts,
        "report_store": _report_store_summary(
            report_item_verdicts, report_store_skipped
        ),
        "lock_files": lock_reports,
        "lock_files_removed": sum(1 for item in lock_reports if item.get("removed")),
        "already_removed": bool(already_removed_run),
        "already_removed_run": already_removed_run,
        "already_removed_worktree": already_removed_worktree,
        "ended_cleanup": ended_cleanup,
        "run_lock": run_lock_reports,
        "unledgered_run_directories": unledgered_run_reports,
        "unledgered_run_directories_removed": sum(
            1 for item in unledgered_run_reports if item.get("removed")
        ),
        "ledger_indexes": ledger_index_reports,
        "ledger_indexes_removed": sum(
            1 for item in ledger_index_reports if item.get("removed")
        ),
        "persisted_memos": persisted_memo_reports,
        "persisted_memos_removed": sum(
            1 for item in persisted_memo_reports if item.get("removed")
        ),
        "event_log_retirement": event_log_retirement,
        "scratch": (
            garbage_collect_orphan_scratch(apply=apply) if run_id is None else None
        ),
    }


# ── Scratch directories ─────────────────────────────────────────────────────
#
# The disk that fills is not the worktree pool but the node-local temp tree: a
# run's own scratch directory sits beneath a reckon-owned root, but a run before
# this rule made trees at explicit `/tmp/<name>` paths its brief named, which
# nothing that knows the run could find. Two facts settle what may be removed.
# The run's terminal record — a ledger row written by promotion, or a discard
# marker — licenses removal. A live pointer forbids it whatever the directory's
# age, because a complete-but-unpromoted run is revisited hours after its worker
# exits and an age-keyed reaper would delete the scratch a resume needs. A tree
# the node owns but no run can be attributed to is reported by the survey and
# left to the orphan sweep, which removes it by age once its ctime is older than
# SCRATCH_GRACE_SECONDS and no process holds it: the survey cannot name its
# owner, so it does not delete it, and the sweep is the one place that decision
# is made. This is the same rule promotion's release step already applies to a
# run's own scratch, exposed as a survey over the whole root.

SCRATCH_LIVE = "live"


SCRATCH_TERMINAL = "terminal"


SCRATCH_UNATTRIBUTED = "unattributed"


# A stray tree beside the scratch root is measured with a bound, because the
# node's temp tree is shared and a single unattributed directory there can hold
# a whole corpus; the figure names a tree that filled the disk, it is not an
# accounting figure a caller reconciles against.
_UNATTRIBUTED_SIZE_LIMIT = 200_000


SCRATCH_GRACE_SECONDS = 2 * 60 * 60
SCRATCH_ACTIVITY_SECONDS = 5.0
SCRATCH_PASS_SECONDS = 5.0


def _scratch_ctime(path: Path) -> float:
    """Read directory ctime, which archive extraction cannot backdate."""
    return path.stat().st_ctime


def _scratch_activity(
    path: Path, deadline: float, *, ctime_matters: bool = True
) -> tuple[float, int]:
    """Read the newest mutation and logical bytes without following symlinks.

    Directory ctime alone misses writes to existing descendants. Both ctime
    and mtime matter: extraction can preserve old mtimes, while a future mtime
    must conservatively keep a tree. A partial walk never licenses removal.

    ``ctime_matters=False`` reads mtime alone: extraction is what produces a
    file whose mtime is old and whose ctime cannot be backdated, so judging
    a record by ctime would report every write in place as new.
    """

    def unreadable(error: OSError) -> None:
        raise error

    def stamp(metadata) -> float:
        if ctime_matters:
            return max(metadata.st_ctime, metadata.st_mtime)
        return metadata.st_mtime

    metadata = path.lstat()
    if stat.S_ISREG(metadata.st_mode):
        return stamp(metadata), metadata.st_size
    latest = _scratch_ctime(path) if ctime_matters else metadata.st_mtime
    size = 0
    for directory, directories, files in os.walk(
        path, followlinks=False, onerror=unreadable
    ):
        for entry in [
            Path(directory),
            *(Path(directory) / name for name in directories + files),
        ]:
            if time.monotonic() >= deadline:
                raise TimeoutError("scratch activity census exceeded its bound")
            metadata = entry.lstat()
            latest = max(latest, stamp(metadata))
            if stat.S_ISREG(metadata.st_mode):
                size += metadata.st_size
    return latest, size


def _scratch_process_holders(root: Path, *, depth: int = 1) -> dict[str, list[int]]:
    """Read cwd and fd holders grouped at the requested scratch depth.

    Two path components distinguish an idle copy from a worker using another
    entry in the same live run, without rescanning /proc for every copy.
    """
    holders: dict[str, list[int]] = {}
    proc = Path("/proc")
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        for link in (entry / "cwd", *(entry / "fd").glob("*")):
            try:
                relative = link.resolve().relative_to(root)
            except (OSError, ValueError):
                continue
            if relative.parts:
                key = str(Path(*relative.parts[:depth]))
                holders.setdefault(key, []).append(int(entry.name))
    return holders


def _stale_live_scratch_entries(
    directory: Path,
    owner: Mapping[str, Any],
    holders: Mapping[str, list[int]],
    *,
    stamp: float,
    grace_seconds: float,
    after: str = "",
    advance: Callable[[str], None] | None = None,
    pass_deadline: float = float("inf"),
) -> tuple[list[dict[str, Any]], bool]:
    """Inspect live children fairly without licensing their removal."""
    entries = []
    children = sorted(directory.iterdir())
    split = bisect.bisect_right([child.name for child in children], after)
    children = children[split:] + children[:split]
    complete = True
    for child in children:
        if time.monotonic() >= pass_deadline:
            return entries, False
        if advance is not None:
            advance(child.name)
        if child.is_symlink() or holders.get(str(Path(directory.name) / child.name)):
            continue
        try:
            latest, size = _scratch_activity(
                child, time.monotonic() + SCRATCH_ACTIVITY_SECONDS
            )
        except (OSError, TimeoutError):
            complete = False
            continue
        age = max(0.0, stamp - latest)
        if age >= grace_seconds:
            entries.append(
                {
                    "path": str(child),
                    "bytes": size,
                    "inactivity_seconds": age,
                    "run_id": directory.name,
                    "project": str(owner.get("project") or ""),
                    "session": str(owner.get("session") or ""),
                    "reason": "inactive entry retained because its run is live",
                }
            )
    return entries, complete


def scratch_root_pairs_with_state_home(
    *,
    scratch_root: str | Path | None = None,
    state_runs_root: str | Path | None = None,
) -> bool:
    """Whether a pass knows both the scratch root it removes from and its home.

    Removing a run-named directory is irreversible, and the copies under the
    host-wide default root belong to the runs of the operator's own state home.
    A private home cannot see those runs' live pointers, and the holder scan
    cannot see a worker that is between turns with its cwd in its worktree, so a
    pass that reads one tree and removes under the other would delete a live
    run's scratch. The two are therefore taken together: both named by the
    caller, both taken from the environment, or both left at their defaults.
    """
    from reckon.crew.dispatch import WORKER_SCRATCH_ROOT_ENV

    if scratch_root is not None or state_runs_root is not None:
        return scratch_root is not None and state_runs_root is not None
    return bool(os.environ.get("RECKON_HOME")) == bool(
        os.environ.get(WORKER_SCRATCH_ROOT_ENV)
    )


def garbage_collect_orphan_scratch(
    *,
    apply: bool = False,
    now: float | None = None,
    grace_seconds: float = SCRATCH_GRACE_SECONDS,
    inspect_activity: bool = False,
    record_removal: Callable[[dict[str, Any]], None] | None = None,
    cursor_path: Path | None = None,
) -> dict[str, Any]:
    """Recheck one candidate at a time, recording intent before any deletion.

    Each activity walk gets its own five-second bound. An automatic pass also
    has a five-second scheduling budget, checked between candidates, and saves
    its position before a walk: even an interrupted pass resumes beyond a tree
    that consumed its time. The recorder must durably acknowledge an intent
    before returning; a failed completion leaves that intent recoverable.
    """
    from reckon._store import write_json_atomically
    from reckon.crew.dispatch import tree_size_bytes, worker_scratch_root

    root = worker_scratch_root()
    if not scratch_root_pairs_with_state_home():
        return {
            "root": str(root),
            "entries": [],
            "removed": [],
            "bytes_freed": 0,
            "withheld": "state and scratch roots differ",
        }
    if root.is_symlink() or root.resolve() != root.absolute():
        raise CrewError(f"scratch sweep refuses noncanonical root {root}")
    if not root.exists():
        return {"root": str(root), "entries": [], "removed": [], "bytes_freed": 0}
    if not root.is_dir() or not Path("/proc").is_dir():
        raise CrewError(f"scratch sweep cannot safely inspect {root} and /proc")
    if grace_seconds < 0:
        raise ValueError("scratch grace must be nonnegative")
    stamp = time.time() if now is None else now
    live_runs = {str(row.get("run_id") or ""): row for row in list_live()}
    detailed_holders = (
        _scratch_process_holders(root, depth=2) if inspect_activity else {}
    )
    holders: dict[str, list[int]] = {}
    if inspect_activity:
        for path, pids in detailed_holders.items():
            holders.setdefault(Path(path).parts[0], []).extend(pids)
    else:
        holders = _scratch_process_holders(root)
    cursor: dict[str, Any] = {"after": "", "live": {}}
    if cursor_path is not None:
        with contextlib.suppress(FileNotFoundError):
            cursor = json.loads(cursor_path.read_text())
        if (
            not isinstance(cursor, dict)
            or not isinstance(cursor.get("after"), str)
            or not isinstance(cursor.get("live"), dict)
            or not all(isinstance(value, str) for value in cursor["live"].values())
        ):
            raise CrewError("scratch sweep cursor is unreadable")
        cursor["live"] = {
            name: after for name, after in cursor["live"].items() if name in live_runs
        }

    def advance(name: str, child: str | None = None) -> None:
        if cursor_path is None:
            return
        if child is None:
            cursor["after"] = name
        else:
            cursor["live"][name] = child
        write_json_atomically(cursor_path, cursor, fsync_directory=True)

    children = sorted(root.iterdir())
    split = bisect.bisect_right([child.name for child in children], cursor["after"])
    children = children[split:] + children[:split]
    pass_deadline = (
        time.monotonic() + SCRATCH_PASS_SECONDS
        if cursor_path is not None
        else float("inf")
    )
    entries: list[dict[str, Any]] = []
    removed: list[str] = []
    stale_live_entries: list[dict[str, Any]] = []
    bytes_freed = 0
    entries_complete = True
    live_entries_complete = True

    def refusal(child: Path) -> str:
        current_holders = _scratch_process_holders(root)
        if pointer_path(child.name).exists():
            return "live pointer appeared during sweep"
        if current_holders.get(child.name):
            return f"held by process {current_holders[child.name]}"
        if child.is_symlink() or child.resolve().parent != root:
            return "path left configured scratch root"
        if stamp - _scratch_ctime(child) < grace_seconds:
            return "ctime refreshed during sweep"
        return ""

    def remove(entry: dict[str, Any]) -> None:
        child = Path(entry["path"])
        entry["withheld"] = refusal(child)
        if entry["withheld"]:
            return
        entry["reason"] = "no live run or process; inactivity grace elapsed"
        entry["removal_id"] = uuid.uuid4().hex
        if record_removal is not None:
            record_removal({**entry, "state": "intent"})
        # Publication can block on storage. Claims and every descendant must
        # be checked after its acknowledgement, with no further writes between
        # a successful activity walk and removal.
        entry["withheld"] = refusal(child)
        if not entry["withheld"] and inspect_activity:
            before = (entry["ctime_age_seconds"], entry["bytes"])
            try:
                latest, size = _scratch_activity(
                    child, time.monotonic() + SCRATCH_ACTIVITY_SECONDS
                )
            except (OSError, TimeoutError) as exc:
                entry["withheld"] = f"activity unreadable after intent: {exc}"
            else:
                age = max(0.0, stamp - latest)
                entry["bytes"] = size
                entry["ctime_age_seconds"] = age
                if stamp - latest < grace_seconds:
                    entry["withheld"] = "descendant refreshed after intent"
                elif (age, size) != before:
                    entry["withheld"] = "descendant activity changed after intent"
        if entry["withheld"]:
            if record_removal is not None:
                record_removal(
                    {
                        **entry,
                        "state": "retained",
                        "reason": entry["withheld"],
                    }
                )
            return
        shutil.rmtree(child)
        entry["removed"] = True
        removed.append(str(child))
        if record_removal is not None:
            record_removal({**entry, "state": "complete"})

    for child in children:
        if time.monotonic() >= pass_deadline:
            entries_complete = False
            break
        advance(child.name)
        if child.is_symlink() or not child.is_dir():
            entries.append(
                {
                    "path": str(child),
                    "bytes": 0,
                    "removed": False,
                    "withheld": "not a real directory",
                }
            )
            continue
        size = None if inspect_activity else tree_size_bytes(child)
        age = max(0.0, stamp - _scratch_ctime(child))
        reason = ""
        if child.name in live_runs:
            reason = "live pointer"
            # A live run's copy is sized here as well as an unowned one. This
            # census is the only place a run's tree may be walked: the pass that
            # decides whether to reclaim an over-budget copy runs ahead of every
            # launch and resume and must read the size it was given rather than
            # arrive at one itself. A walk that runs past its bound records no
            # size, and a copy with no published size is never reclaimed.
            if size is None and _RUN_NAMED_SCRATCH.match(child.name):
                try:
                    latest, size = _scratch_activity(
                        child, time.monotonic() + SCRATCH_ACTIVITY_SECONDS
                    )
                    age = max(0.0, stamp - latest)
                except (OSError, TimeoutError):
                    size = None
        elif holders.get(child.name):
            reason = f"held by process {holders[child.name]}"
        elif age < grace_seconds:
            reason = f"ctime within {grace_seconds} second grace"
        elif inspect_activity:
            try:
                latest, size = _scratch_activity(
                    child, time.monotonic() + SCRATCH_ACTIVITY_SECONDS
                )
                age = max(0.0, stamp - latest)
                if age < grace_seconds:
                    reason = "descendant touched within grace"
            except (OSError, TimeoutError) as exc:
                reason = f"activity unreadable: {exc}"
        entry: dict[str, Any] = {
            "path": str(child),
            "bytes": size,
            "ctime_age_seconds": age,
            "removed": False,
            "withheld": reason,
        }
        entries.append(entry)
        if apply and not reason:
            remove(entry)
            if entry["removed"]:
                bytes_freed += entry["bytes"]
        if inspect_activity and child.name in live_runs:
            try:
                live_entries, complete = _stale_live_scratch_entries(
                    child,
                    live_runs[child.name],
                    detailed_holders,
                    stamp=stamp,
                    grace_seconds=grace_seconds,
                    after=cursor["live"].get(child.name, ""),
                    advance=lambda name, owner=child.name: advance(owner, name),
                    pass_deadline=pass_deadline,
                )
                stale_live_entries.extend(live_entries)
                live_entries_complete = live_entries_complete and complete
            except (OSError, TimeoutError) as exc:
                live_entries_complete = False
                entry["live_entries_error"] = str(exc)
    return {
        "root": str(root),
        "entries": entries,
        "removed": removed,
        "bytes_freed": bytes_freed,
        "entries_complete": entries_complete,
        "stale_live_entries": stale_live_entries,
        "live_entries_complete": live_entries_complete,
        "would_free_bytes": sum(
            row["bytes"]
            for row in entries
            if not row["withheld"] and row["bytes"] is not None
        ),
    }


RUN_SCRATCH_SETTLED = "settled"


RUN_SCRATCH_LIVE = "live"


RUN_SCRATCH_HELD = "held"


RUN_SCRATCH_UNENDED = "unended"


RUN_SCRATCH_FRESH_ORPHAN = "fresh-orphan"


RUN_SCRATCH_RECLAIMED = "reclaimed"


#: Beside the run's own record. A reclaimed copy outlives its live pointer, so
#: the run's directory is the one place a reader on any host can find the sizes
#: that were freed and the census they were read from.
SCRATCH_REMOVAL_RECEIPT = "scratch-removal.json"


_RUN_NAMED_SCRATCH = re.compile(r"^r-\d{8}T\d{12}(?:-|$)")


def _run_directory_records_end(run_directory: Path) -> bool:
    """Whether a run's own directory carries the record that it ended.

    A supervisor writes ``exit.json`` beside the attempt's own exit record when
    the worker process ends, and a discarded run leaves its discard marker. Both
    record an end but can survive a resume, so the caller also checks the
    current run identity and live pointers. A directory holding neither belongs
    to a run that is still working or one whose supervisor died before writing
    the record, and its scratch is not settled on that reading alone.
    """
    if (run_directory / "exit.json").is_file():
        return True
    if (run_directory / "discard.json").is_file():
        return True
    return any(run_directory.glob("attempt-*-exit.json"))


#: The states in which this pass is licensed to remove a copy.
REMOVABLE_RUN_SCRATCH_STATES = frozenset({RUN_SCRATCH_SETTLED, RUN_SCRATCH_RECLAIMED})


def _published_scratch_census() -> dict[str, Any] | None:
    """This host's published scratch census, or ``None`` when it published none."""
    from reckon.crew.fleet_supervisor import published_scratch_census

    try:
        return published_scratch_census()
    except (OSError, ValueError):
        return None


def _census_sizes(
    census: Mapping[str, Any] | None, scratch: Path
) -> tuple[dict[str, int], str]:
    """The sizes a census publishes for this host's scratch root, and its time.

    A census taken of another root is not evidence about this one: the entries
    name paths the caller would not remove from, and a size read from them
    could license removing the wrong tree.
    """
    if not census:
        return {}, ""
    try:
        root = Path(str(census.get("root") or ""))
    except (TypeError, ValueError):
        return {}, ""
    # Both roots are canonical on their writer's side — the census refuses to
    # publish, and the settle fixes, a root whose absolute path is not its
    # resolved path — so comparing the absolute forms identifies them without
    # touching the filesystem here.
    if root.absolute() != scratch.absolute():
        return {}, ""
    sizes: dict[str, int] = {}
    for entry in census.get("entries") or ():
        if not isinstance(entry, Mapping) or entry.get("removed"):
            continue
        path = str(entry.get("path") or "")
        value = entry.get("bytes")
        if path and isinstance(value, int) and not isinstance(value, bool):
            sizes[path] = max(0, value)
    return sizes, str(census.get("utc") or "")


def _worker_proven_exited(record: Mapping[str, Any]) -> tuple[bool | None, bool]:
    """Whether the record's worker has provably exited, read where the tree is.

    The liveness owner answers ``(alive, proven)``. Only a proven death may
    license removing a copy a live pointer still names, so an unreadable
    reading proves nothing and the copy is kept.
    """
    from reckon.crew.recovery_liveness import local_liveness

    try:
        alive, proven = local_liveness(record)
    except Exception:  # noqa: BLE001 - an unreadable reading proves nothing
        return None, False
    return alive, bool(proven)


def _live_copy_state(
    record: Mapping[str, Any], size: int | None, *, budget_bytes: int
) -> tuple[str, str]:
    """Classify a copy whose run still holds its live pointer.

    Kept unless the census published a size above the per-run budget and the
    worker's exit is proven here. Every other reading — no published size, a
    copy within the budget, a worker that is alive or unknown — keeps it.
    """
    if size is None:
        return RUN_SCRATCH_LIVE, "live pointer; no published size"
    if size <= budget_bytes:
        return RUN_SCRATCH_LIVE, "live pointer; within the per-run budget"
    alive, proven = _worker_proven_exited(record)
    if alive is False and proven:
        return RUN_SCRATCH_RECLAIMED, "worker exited; scratch above the per-run budget"
    return RUN_SCRATCH_LIVE, "live pointer; worker not proven exited"


def _write_scratch_removal_receipt(
    run_directory: Path,
    entry: Mapping[str, Any],
    *,
    budget_bytes: int,
    census_utc: str,
) -> tuple[Path | None, str]:
    """Record a reclaimed copy beside the run's own record.

    Answers the receipt's path and, when it could not be written, the reason.
    The receipt is written after the tree is gone, because the tree is what the
    space is needed for; a receipt that cannot be written is reported on the
    entry rather than allowed to undo a completed removal.
    """
    from datetime import UTC, datetime

    from reckon._store import write_json_atomically

    receipt = run_directory / SCRATCH_REMOVAL_RECEIPT
    payload = {
        "run_id": entry["run_id"],
        "scratch_removed": True,
        "scratch_removed_paths": [{"path": entry["path"], "bytes": entry["bytes"]}],
        "scratch_bytes": entry["bytes"],
        "scratch_host": socket.gethostname(),
        "scratch_withheld": "",
        "reason": "worker exited and the copy exceeded the per-run budget",
        "budget_bytes": budget_bytes,
        "bytes_source": "published scratch census",
        "census_utc": census_utc,
        "removed_at": datetime.now(UTC).isoformat(),
    }
    try:
        write_json_atomically(receipt, payload, fsync_directory=True)
    except OSError as exc:
        return None, str(exc)
    return receipt, ""


def settle_run_scratch(
    *,
    apply: bool = True,
    now: float | None = None,
    root: str | Path | None = None,
    runs_root: str | Path | None = None,
    budget_bytes: int | None = None,
    census: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Remove every run-named scratch copy whose run is over, on this host.

    A release removes the copy on the host that runs it. The copy a worker made
    on its own node outlives that release: the two hosts share the crew home but
    not their node-local temp trees, so nothing on the promoting host can see
    the other copy. This pass is the one that removes it, and it runs on every
    host that can hold one — from a launch, from a step-placed worker's start,
    and from the hourly retention sweep.

    The decision is made from the crew home, which every host shares, and never
    from a project ledger: a directory named for a run whose run directory
    records that the run ended, and that neither the current run identity nor a
    live pointer names and no process holds, is removed at once with no age
    wait. The run-directory pass retires a finished run's directory after its
    grace, so a copy can outlive its record; such a copy is removed under the
    same ``SCRATCH_GRACE_SECONDS`` rule the orphan sweep
    applies, after the same holder check. A directory not named for a run is
    left to :func:`garbage_collect_orphan_scratch`.

    ``root`` and ``runs_root`` name the scratch root and the state home a
    caller relocated. The two are taken together: the pass removes nothing
    unless both are named, both come from the environment, or both are left at
    their defaults, because a tree named on one side and read from the other
    leaves it unable to see the live pointers that protect the copies it would
    delete.

    A copy whose run still holds its live pointer is reclaimed when the worker
    process of that run has provably exited and the copy is larger than
    ``budget_bytes``, the per-run scratch budget. A delivered run keeps its
    pointer until it lands, so this is the only point at which its over-budget
    tree is freed without waiting for the landing. The size is read from
    ``census`` — this host's published scratch census, supplied by the caller or
    read from the published reading — and never by walking the tree here, for
    the same reason only a copy about to be removed is sized: this pass runs
    ahead of every launch and resume. A copy with no published size, or whose
    worker's exit cannot be proven on this host, is left. Each removal is
    recorded as a receipt beside the run's own record, with the bytes freed and
    the census they were read from; a resumed run then starts with a fresh tree.
    """
    from reckon.crew.dispatch import tree_size_bytes, worker_scratch_root
    from reckon.crew.runs import run_dir

    scratch = Path(root) if root is not None else worker_scratch_root()
    if not scratch_root_pairs_with_state_home(
        scratch_root=root, state_runs_root=runs_root
    ):
        return {
            "root": str(scratch),
            "entries": [],
            "removed": [],
            "bytes_freed": 0,
            "withheld": "state and scratch roots differ",
        }
    if scratch.is_symlink() or scratch.resolve() != scratch.absolute():
        raise CrewError(f"scratch settling refuses noncanonical root {scratch}")
    if not scratch.is_dir():
        return {"root": str(scratch), "entries": [], "removed": [], "bytes_freed": 0}
    stamp = time.time() if now is None else now
    live_records = {str(record.get("run_id") or ""): record for record in list_live()}
    current_run_id = os.environ.get("RECKON_RUN_ID", "")
    holders = _scratch_process_holders(scratch)
    home = Path(runs_root) if runs_root is not None else None
    if budget_bytes is None:
        from reckon.crew.dispatch import WORKER_SCRATCH_BUDGET_BYTES

        budget_bytes = WORKER_SCRATCH_BUDGET_BYTES
    # The census is read the first time a copy a live pointer names is found. A
    # host with nothing of that shape pays no read at all, which is the usual
    # case on the launch path this pass runs ahead of.
    census_sizes: dict[str, int] | None = None
    census_utc = ""

    def sizes_from_census() -> dict[str, int]:
        nonlocal census_sizes, census_utc
        if census_sizes is None:
            reading = census if census is not None else _published_scratch_census()
            census_sizes, census_utc = _census_sizes(reading, scratch)
        return census_sizes

    entries: list[dict[str, Any]] = []
    removed: list[str] = []
    bytes_freed = 0
    for child in sorted(scratch.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        name = child.name
        if not _RUN_NAMED_SCRATCH.match(name):
            continue
        directory = (home / name) if home is not None else run_dir(name)
        age = max(0.0, stamp - _scratch_ctime(child))
        # A resumed step creates its scratch before entering the worker and
        # can still carry an earlier attempt's exit record while its pointer
        # is not yet visible. Its own launch identity already proves it live.
        if name == current_run_id:
            state, reason = RUN_SCRATCH_LIVE, "current run"
        elif name in live_records:
            state, reason = _live_copy_state(
                live_records[name],
                sizes_from_census().get(str(child)),
                budget_bytes=budget_bytes,
            )
        elif holders.get(name):
            state, reason = RUN_SCRATCH_HELD, f"held by process {holders[name]}"
        elif not directory.is_dir():
            if age < SCRATCH_GRACE_SECONDS:
                state = RUN_SCRATCH_FRESH_ORPHAN
                reason = f"no run directory; ctime within {SCRATCH_GRACE_SECONDS} second grace"
            else:
                state, reason = RUN_SCRATCH_SETTLED, "no run directory; past the grace"
        elif _run_directory_records_end(directory):
            state, reason = RUN_SCRATCH_SETTLED, "run recorded its end"
        else:
            state, reason = RUN_SCRATCH_UNENDED, "run directory records no end"
        # A settled copy is sized here, as it dies. A reclaimed one already has
        # its size from the census, and nothing else is sized at all.
        size = None
        if state == RUN_SCRATCH_SETTLED:
            size = tree_size_bytes(child)
        elif state == RUN_SCRATCH_RECLAIMED:
            size = sizes_from_census().get(str(child))
        entry: dict[str, Any] = {
            "run_id": name,
            "path": str(child),
            # Only a copy this pass is about to remove is sized. Sizing walks
            # every file beneath it, and a live run's scratch can hold tens of
            # thousands; this pass runs ahead of every launch and resume, so
            # walking the live trees each time held a resume's reservation
            # past the bound that reclaims it, and the run never launched.
            "bytes": size,
            "ctime_age_seconds": age,
            "state": state,
            "withheld": reason if state not in REMOVABLE_RUN_SCRATCH_STATES else "",
            "removed": False,
        }
        if state == RUN_SCRATCH_RECLAIMED:
            entry["census_utc"] = census_utc
            entry["budget_bytes"] = budget_bytes
        entries.append(entry)
        if state not in REMOVABLE_RUN_SCRATCH_STATES or not apply:
            continue
        from reckon.crew.runs import pointer_path

        if state == RUN_SCRATCH_SETTLED:
            # Recheck the two live facts before deleting: a pointer may have
            # been written and a process may have entered the directory while
            # it was sized, and either makes the copy one a running worker
            # still needs.
            if pointer_path(name).exists():
                entry["withheld"] = "live pointer appeared during settling"
                continue
        else:
            # The pointer is expected to remain. What must still hold is that
            # no worker has picked the run back up since the census was read.
            alive, proven = _worker_proven_exited(live_records[name])
            if alive is not False or not proven:
                entry["withheld"] = "worker no longer reads as exited"
                continue
        if _scratch_process_holders(scratch).get(name):
            entry["withheld"] = "held by a process that appeared during settling"
            continue
        if not directory.is_dir() and age < SCRATCH_GRACE_SECONDS:
            entry["withheld"] = "run directory vanished within the grace"
            continue
        shutil.rmtree(child)
        entry["removed"] = True
        removed.append(str(child))
        bytes_freed += entry["bytes"]
        if state == RUN_SCRATCH_RECLAIMED:
            receipt, unwritten = _write_scratch_removal_receipt(
                directory,
                entry,
                budget_bytes=budget_bytes,
                census_utc=census_utc,
            )
            if receipt is not None:
                entry["receipt"] = str(receipt)
            else:
                entry["receipt_withheld"] = unwritten
    return {
        "root": str(scratch),
        "entries": entries,
        "removed": removed,
        "bytes_freed": bytes_freed,
    }


def _scratch_disposition(
    path: Path,
    *,
    live_ids: set[str],
    ledgered: set[str],
    discard_recorded: set[str],
) -> str:
    """Classify one scratch directory by the run's own records, never by age.

    The single decision point for removal, kept as its own function so a test
    can replace it: the declared mutation for this survey makes the disposition
    depend on the directory's age instead, under which a complete-but-unpromoted
    run's scratch is deleted and the case keeping it fails.
    """
    run_id = path.name
    if run_id in live_ids:
        return SCRATCH_LIVE
    if run_id in ledgered or run_id in discard_recorded:
        return SCRATCH_TERMINAL
    return SCRATCH_UNATTRIBUTED


def _processes_holding(path: Path) -> list[dict[str, Any]] | None:
    """Name the processes holding ``path`` as their cwd or as an open file.

    The one holder scan in the package. It answers two questions that used to
    have two implementations: what a survey should report about a tree nobody
    owns, and whether an ``index.lock`` still has a live writer. git writes no
    owner into that lock, so ``/proc/<pid>/fd`` is the only local evidence that
    no process holds it, and a second scan with slightly different matching
    was a second answer to one question.

    Read-only and best-effort: a process may exit mid-scan, and a scan that
    raised would turn a report into a refusal. A holder is only ever reported,
    never killed — the survey's whole point is to let a human decide what a
    tree nobody owns is doing.

    ``None`` is the scan's own failure, not an empty answer: a ``/proc`` that
    cannot be read proves nothing either way, and a caller judging whether a
    holder exists must not read that as "nobody holds it".
    """
    holders: list[dict[str, Any]] = []
    try:
        entries = sorted(Path("/proc").iterdir())
    except OSError:  # pragma: no cover - an unreadable /proc answers "unknown".
        return None
    target = path.resolve()
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        for link in (entry / "cwd", *sorted((entry / "fd").glob("*"))):
            try:
                resolved = link.resolve()
            except OSError:
                continue
            if resolved == target or resolved.is_relative_to(target):
                holders.append({"pid": pid, "via": link.name})
                break
    return holders


def garbage_collect_scratch(
    *,
    repo: str | Path,
    project: str | None = None,
    apply: bool = False,
    scratch_root: str | Path | None = None,
    tmp_root: str | Path | None = None,
) -> dict[str, Any]:
    """Survey the node-local scratch directories and remove the terminal ones.

    A run's scratch directory is removed here only when the run has no live
    pointer and its terminal record exists — a ledger row or a discard marker —
    and this survey's own decision is never made by age. Every path and its
    size are named in the result before anything is deleted, and the whole
    survey is a dry run unless ``apply`` is given. A directory no run can be
    attributed to, whether beneath the scratch root or a stray tree beside
    it, is reported here with its ctime, its size and any process holding
    it, and is left for the orphan sweep:
    :func:`garbage_collect_orphan_scratch` removes such a directory by age,
    once its ctime is older than SCRATCH_GRACE_SECONDS (7200 seconds), after
    re-checking live pointers and holders. So the two agree — an unattributed
    directory is removed by age, and only by that sweep.
    """
    from reckon.crew.dispatch import tree_size_bytes, worker_scratch_root
    from reckon.crew.promotion import discard_record_path

    root = Path(scratch_root) if scratch_root is not None else worker_scratch_root()
    root = root.resolve()
    tmp = Path(tmp_root).resolve() if tmp_root is not None else root.parent
    ledgered = _ledgered_run_ids(repo, project)
    live_ids = {str(record.get("run_id") or "") for record in list_live()}

    children: list[Path] = []
    if root.is_dir():
        children = sorted(
            path for path in root.iterdir() if path.is_dir() and not path.is_symlink()
        )
    discard_recorded = {
        path.name for path in children if discard_record_path(path.name).is_file()
    }

    directories: list[dict[str, Any]] = []
    removed: list[str] = []
    for child in children:
        state = _scratch_disposition(
            child,
            live_ids=live_ids,
            ledgered=ledgered,
            discard_recorded=discard_recorded,
        )
        size = tree_size_bytes(child)
        report: dict[str, Any] = {
            "run_id": child.name,
            "path": str(child),
            "bytes": size,
            "state": state,
            "removed": False,
        }
        if state == SCRATCH_UNATTRIBUTED:
            report["ctime"] = _iso_ctime(child)
            # A survey reports what it saw; an unreadable scan is an empty
            # holder list here rather than an unknown, because nothing is
            # decided from it.
            report["held_by"] = _processes_holding(child) or []
        if state == SCRATCH_TERMINAL and apply:
            shutil.rmtree(child)
            report["removed"] = True
            removed.append(str(child))
        directories.append(report)

    unattributed: list[dict[str, Any]] = []
    if tmp.is_dir() and tmp != root:
        for child in sorted(
            path for path in tmp.iterdir() if path.is_dir() and not path.is_symlink()
        ):
            if child.resolve() == root:
                continue
            try:
                if child.stat().st_uid != os.getuid():
                    continue
            except OSError:
                continue
            unattributed.append(
                {
                    "path": str(child),
                    "bytes": tree_size_bytes(child, limit=_UNATTRIBUTED_SIZE_LIMIT),
                    "ctime": _iso_ctime(child),
                    "held_by": _processes_holding(child) or [],
                }
            )

    return {
        "dry_run": not apply,
        "scratch_root": str(root),
        "directories": directories,
        "removed": removed,
        "unattributed": unattributed,
    }


#: How many run directories one sweep removes. A pass over a large backlog is
#: kept short on shared storage at this rate, and the next hour takes the rest,
#: so a sweep that runs unattended never holds the disk for a long stretch. The
#: first passes reclaim the accumulated backlog at this rate.
RETENTION_SWEEP_LIMIT = 500

#: The user units that run the retention sweep on its own clock.
RETENTION_SERVICE_NAME = "reckon-crew-retention.service"
RETENTION_TIMER_NAME = "reckon-crew-retention.timer"
RETENTION_BOOT_DELAY = "2min"
RETENTION_INTERVAL = "1h"

#: The one file a pass appends its removals to, under the crew home, and the
#: size at which it rotates to a single ``.1`` sibling. A pass that removed
#: nothing writes nothing, so the log carries removals rather than heartbeat
#: noise and can be read to see what the sweep took and when.
RETENTION_LOG_NAME = "retention-sweep.log"
RETENTION_LOG_MAX_BYTES = 2 * 1024 * 1024

#: The file a pass persists its position in, under the crew home: the name of
#: the last sorted directory it examined. The next pass resumes just after it
#: and wraps to the head once it reaches the end, so a long run of permanently
#: withheld directories (a review still owed, a derived figure still missing)
#: is passed over once per cycle instead of consuming every pass's budget. An
#: empty cursor is a fresh cycle.
RETENTION_CURSOR_NAME = "retention-cursor.json"

#: How many directories a pass examines between progress lines on stderr.
RETENTION_PROGRESS_EVERY = 10

#: The phases a pass times. Each prints one line to stderr as it completes, so a
#: pass killed under its timeout still leaves a record of how far it got.
RETENTION_PHASES = (
    "identities",
    "ledger",
    "judge",
    "trash",
    "scratch",
    "cache",
    "store",
    "export",
    "log",
)


def retention_log_path() -> Path:
    """The file a sweep appends its removals to, under the crew home."""
    return runs_dir().parent / "logs" / RETENTION_LOG_NAME


def retention_cursor_path() -> Path:
    """The file a pass persists its position in, under the crew home.

    ``RECKON_RETENTION_CURSOR`` names the file directly. A pass run against the
    production store from a fenced or read-only home uses it to keep the cursor
    somewhere writable rather than declining to advance its position.
    """
    override = os.environ.get("RECKON_RETENTION_CURSOR")
    if override:
        return Path(override)
    return runs_dir().parent / RETENTION_CURSOR_NAME


def _read_retention_cursor() -> str:
    """The last directory a previous pass examined, or empty for a fresh cycle.

    A missing, unreadable or malformed cursor reads as a fresh cycle: the pass
    starts at the head of the sorted list rather than declining to judge.
    """
    try:
        payload = json.loads(retention_cursor_path().read_text())
    except (OSError, ValueError):
        return ""
    if isinstance(payload, Mapping):
        return str(payload.get("after") or "")
    return ""


def _write_retention_cursor(after: str) -> None:
    """Persist the last directory a pass examined, or clear it at cycle end."""
    path = retention_cursor_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(path.name + ".tmp")
    staged.write_text(json.dumps({"after": after}) + "\n")
    os.replace(staged, path)


def _emit_phase(phase: str, started: float, seconds: dict[str, float]) -> None:
    """Print one phase's wall seconds to stderr and record it in the report."""
    elapsed = time.perf_counter() - started
    seconds[phase] = elapsed
    sys.stderr.write(f"retention phase {phase} {elapsed:.3f}s\n")
    sys.stderr.flush()


def _emit_progress(examined: int, judged: int, offered: int) -> None:
    """Print a progress line to stderr, unbuffered, while the pass is judging."""
    sys.stderr.write(
        f"retention progress examined={examined} judged={judged} offered={offered}\n"
    )
    sys.stderr.flush()


def _retention_ledger_records(
    projects: list[str], mounted: Mapping[str, Path]
) -> tuple[Path, dict[str, dict[str, Any]], dict[str, str], dict[str, Path]]:
    """Read every mounted project's ledger once, keyed by the run it records.

    Each run directory is judged against the ledger of the project that
    dispatched it, so a run another project dispatched is judged rather than
    skipped. The ledger is read through its index, which is the reader the rest
    of reckon uses, so a sweep never parses an aggregate or a ``crew.json`` to
    learn a run's project. Returns the runs root, the record by run id, the
    project that recorded each run, and the checkout each project resolves in.

    A project with no readable mount is left out: without a checkout there is no
    committed-review store to judge a review-owed run against, so the pass
    declines to judge that project's runs rather than guess.
    """
    runs_root = runs_dir()
    records: dict[str, dict[str, Any]] = {}
    owner: dict[str, str] = {}
    roots: dict[str, Path] = {}
    for name in projects:
        docs = mounted.get(name)
        if docs is None:
            continue
        root = docs.parent
        roots[name] = root
        for record in ledger.runs(name, root=root):
            run_id = str(record.get("run_id") or "")
            if run_id and run_id not in records:
                records[run_id] = record
                owner[run_id] = name
    return runs_root, records, owner, roots


def _retire_run_store(
    roots: Mapping[str, Path],
    *,
    apply: bool,
    now: datetime,
    limit: int,
    vacuum_pages: int,
) -> dict[str, Any]:
    """Retire store history only after live consumers and owed reviews release it."""
    from reckon import run_store
    from reckon.crew.queue_admission import REQUEST_REF_PREFIX, section_waits_for

    if not run_store.store_path().is_file():
        return {"offered": [], "retired": []}
    protected = _live_review_targets()
    for pointer in list_live():
        protected.add(str(pointer.get("run_id") or ""))
        protected.update(
            ref.removeprefix(REQUEST_REF_PREFIX)
            for ref in section_waits_for(pointer)
            if ref.startswith(REQUEST_REF_PREFIX)
        )

    def released(record: Mapping[str, Any]) -> bool:
        tier = str(record.get("review_tier") or "").strip().lower()
        return (
            not tier
            or tier == review_tiers.NONE
            or _committed_review_exists(
                str(record["project"]),
                str(record["run_id"]),
                roots[str(record["project"])],
            )
        )

    with run_store.RunStore() as store:
        report = store.retire(
            before=now - timedelta(days=30),
            protected=protected,
            projects=set(roots),
            apply=apply,
            can_retire=released,
            limit=limit,
            vacuum_pages=vacuum_pages,
        )
    for run_id in report["retired"]:
        sys.stderr.write(f"archived run {run_id} to {report['archive']}\n")
    if report["retired"]:
        sys.stderr.write(
            f"incrementally compacted run store pages {report['pages_before']} -> {report['pages_after']}\n"
        )
        sys.stderr.flush()
    if report["maintenance_required"]:
        sys.stderr.write(
            "run store needs one-time incremental-vacuum maintenance; "
            "run python -m reckon.run_store --enable-incremental-vacuum "
            "in a separate all_debug job\n"
        )
        sys.stderr.flush()
    return report


def retention_sweep(
    *,
    project: str | None = None,
    apply: bool = False,
    limit: int = RETENTION_SWEEP_LIMIT,
    store_limit: int = RETIREMENT_BATCH_SIZE,
    store_vacuum_pages: int = INCREMENTAL_VACUUM_PAGES,
    now: datetime | None = None,
    log: Path | None = None,
) -> dict[str, Any]:
    """Retire finished runs' directories across every mounted project.

    This sweeps run directories, worktree trash, scratch and disposable
    caches: it starts no git process and inspects no worktree, because gc's
    worktree checks are where a pass over the whole home spent its time. Trash
    is only listed and removed — a tree reaches it after being moved off its
    registered path and deregistered — so the sweep needs no git. It examines
    at most ``limit`` directories, so one pass stays short on shared storage; the rest wait for
    the next hour. A removal is written to one log under the crew home, and a
    pass that removed nothing writes nothing.

    It also removes the execution identity files of executions that have gone:
    ``--sweep-exec-identities`` alone never ran on a schedule, so every
    maintenance pass makes the same judgment. A file is removed only when the
    process that published it is no longer that process, which is why a live
    run's file survives the pass that runs while it is being written.

    The pass resumes from the cursor the previous pass persisted, so a long run
    of permanently withheld directories at the head of the sorted list is walked
    over once per cycle rather than re-judged on every pass. Each project's
    grace window is resolved once rather than once per directory, and progress
    and per-phase timings go to stderr while stdout keeps the one JSON report,
    so a pass killed under its timeout still leaves a record of how far it got.
    """
    from reckon import flight
    from reckon.crew.terminal_cleanup import sweep_ended_runs

    moment = now or datetime.now(tz=timezone.utc)
    if limit < 1:
        raise CrewError("retention sweep limit must be at least one directory")
    if store_limit < 1 or store_vacuum_pages < 1:
        raise CrewError("store row and compaction page limits must be positive")
    ended_cleanup = sweep_ended_runs(limit=limit) if apply else []
    phase_seconds: dict[str, float] = {}

    started = time.perf_counter()
    identities = sweep_exec_identities(apply=apply)
    _emit_phase("identities", started, phase_seconds)

    started = time.perf_counter()
    mounted = flight.mounted_project_docs()
    projects = [project] if project else sorted(mounted)
    runs_root, records, owner_of, roots = _retention_ledger_records(projects, mounted)
    live_ids = {str(record.get("run_id") or "") for record in list_live()}
    live_review_targets = _live_review_targets()
    review_result_paths: dict[Path, dict[str, list[Path]]] = {}
    unreachable = [name for name in projects if name not in roots]
    # One resolve per project: every directory that project dispatched is judged
    # against the same window, and the config read is the cost this hoists out
    # of the per-directory path.
    grace_seconds = {
        name: _run_directory_grace_seconds(name, root) for name, root in roots.items()
    }
    _emit_phase("ledger", started, phase_seconds)

    offered: list[dict[str, Any]] = []
    withheld: list[dict[str, Any]] = []
    judged = 0
    examined = 0
    started = time.perf_counter()
    if runs_root.is_dir():
        names = sorted(path.name for path in runs_root.iterdir() if path.is_dir())
        cursor = _read_retention_cursor()
        start = bisect.bisect_right(names, cursor) if cursor else 0
        for name in names[start:]:
            if examined >= limit:
                break
            examined += 1
            directory = runs_root / name
            record = records.get(name)
            # A directory no mounted project's ledger records is not this pass's
            # to judge: gc's own unledgered-directory pass owns it.
            if record is not None and name not in live_ids:
                seat = owner_of[name]
                root = roots[seat]
                cutoff = moment - timedelta(seconds=grace_seconds[seat])
                row = _run_directory_retention_report(
                    directory,
                    record,
                    project=str(record.get("project") or seat),
                    repo_root=root,
                    cutoff=cutoff,
                    live_review_targets=live_review_targets,
                    review_result_paths=review_result_paths,
                )
                if row is not None:
                    judged += 1
                    if row["action"] != "prune":
                        withheld.append(row)
                    else:
                        if apply:
                            sys.stderr.write(
                                f"removing run directory {directory} "
                                f"({row['bytes']} bytes)\n"
                            )
                            sys.stderr.flush()
                            shutil.rmtree(directory)
                            row["removed"] = True
                        offered.append(row)
            if examined % RETENTION_PROGRESS_EVERY == 0:
                _emit_progress(examined, judged, len(offered))
        # Only an applied pass persists its position. A diagnostic dry run reads
        # the cursor and leaves it alone, so it cannot carry the hourly pass past
        # candidates it judged and did not remove. A pass that reached the end of
        # the sorted list starts the next one at the head; one that stopped at its
        # limit resumes after the last directory it examined.
        if apply:
            at_end = start + examined >= len(names)
            _write_retention_cursor("" if at_end else names[start + examined - 1])
    elif apply:
        _write_retention_cursor("")
    _emit_phase("judge", started, phase_seconds)

    removed = [row for row in offered if row["removed"]]
    started = time.perf_counter()
    # A release moves a tree aside and deregisters it before the copy's
    # deletion, so sweeping the trash root can never strand a registered tree.
    # The hourly timer is the one pass that runs whatever this host is doing,
    # so a copy a promotion left behind is reclaimed here even when no session
    # runs `crew gc`; each directory removed is printed by name.
    trash_roots: dict[str, Path] = {}
    for candidate in sorted({str(Path(root)) for root in roots.values()}):
        for trash_root in _mounted_trash_roots(Path(candidate)):
            trash_roots.setdefault(str(trash_root), trash_root)
    trash_rows = _sweep_trash_directories(
        trash_roots.values(), apply=apply, announce=sys.stderr
    )
    trash_removed = [str(row["path"]) for row in trash_rows if row.get("removed")]
    _emit_phase("trash", started, phase_seconds)

    started = time.perf_counter()
    # The pass settles this host's scratch copies too. A run's scratch leaves
    # with the run on every host that holds one, and the hourly timer is the one
    # caller that runs whether or not this host launches a worker. It reads the crew
    # home and /proc only, so it keeps the pass's promise of starting no git
    # process.
    settled = settle_run_scratch(apply=apply, now=moment.timestamp())
    settled_removed = list(settled["removed"])
    _emit_phase("scratch", started, phase_seconds)

    started = time.perf_counter()
    indexes = _orphan_ledger_indexes(
        apply=apply,
        now=moment,
        report_removals=True,
        project=project,
        repo=roots.get(project) if project else None,
    )
    picker_views = _expired_picker_views(apply=apply, now=moment)
    persisted_memos = _expired_persisted_memos(apply=apply, now=moment)
    caches_removed = [
        row for row in [*indexes, *picker_views, *persisted_memos] if row["removed"]
    ]
    _emit_phase("cache", started, phase_seconds)

    started = time.perf_counter()
    store_retention = _retire_run_store(
        roots,
        apply=apply,
        now=moment,
        limit=store_limit,
        vacuum_pages=store_vacuum_pages,
    )
    _emit_phase("store", started, phase_seconds)

    from reckon.crew.export_ledger import export_projects

    started = time.perf_counter()
    ledger_exports = export_projects(roots, apply=apply)
    _emit_phase("export", started, phase_seconds)

    started = time.perf_counter()
    written = ""
    if (
        removed
        or settled_removed
        or trash_removed
        or caches_removed
        or store_retention["retired"]
        or identities["removed"]
    ):
        from reckon.crew.watch_unit import _WatchLogStream

        target = log or retention_log_path()
        stream = _WatchLogStream(target, max_bytes=RETENTION_LOG_MAX_BYTES)
        try:
            for row in removed:
                stream.write(f"removed {row['path']} ({row['bytes']} bytes)\n")
            for path in trash_removed:
                stream.write(f"removed worktree trash {path}\n")
            for path in settled_removed:
                stream.write(f"removed scratch {path}\n")
            for row in caches_removed:
                stream.write(f"removed cache {row['path']} ({row['size']} bytes)\n")
            for run_id in store_retention["retired"]:
                stream.write(f"archived run {run_id} to {store_retention['archive']}\n")
            for row in identities["removed"]:
                stream.write(f"removed identity file {row['path']}\n")
        finally:
            stream.close()
        written = str(target)
    _emit_phase("log", started, phase_seconds)

    return {
        "dry_run": not apply,
        "projects": projects,
        "unreachable_projects": unreachable,
        "limit": limit,
        "ended_cleanup": ended_cleanup,
        "exec_identities": {
            "removed": len(identities["removed"]),
            "kept": len(identities["kept"]),
        },
        "examined": examined,
        "judged": judged,
        "offered": offered,
        "withheld": withheld,
        "removed": [row["run_id"] for row in removed],
        "removed_count": len(removed),
        "scratch": settled,
        "scratch_removed": settled_removed,
        "worktree_trash": trash_rows,
        "worktree_trash_removed": len(trash_removed),
        "ledger_indexes": indexes,
        "picker_views": picker_views,
        "persisted_memos": persisted_memos,
        "cache_removed_count": len(caches_removed),
        "run_store": store_retention,
        "ledger_exports": ledger_exports,
        "log": written,
        "phase_seconds": phase_seconds,
    }


def render_retention_service_unit(
    executable: str | Path | None = None,
    *,
    root: str | Path | None = None,
    environment: Mapping[str, str] | None = None,
) -> str:
    """Render the oneshot service that runs the retention pass once.

    ``ExecStart`` is the interpreter that ran the install with
    ``-m reckon.crew.gc --apply --limit N``, so the timer runs a bounded pass
    under the environment the install ran from. ``WorkingDirectory`` is the
    checkout root, which puts that tree on the module search path even where the
    package is not installed into the interpreter's environment.
    """
    from reckon import service

    interpreter = str(executable or sys.executable)
    working_directory = str(root or Path(__file__).resolve().parents[2])
    argv = [
        interpreter,
        "-m",
        "reckon.crew.gc",
        "--apply",
        "--limit",
        str(RETENTION_SWEEP_LIMIT),
    ]
    forwarded = dict(environment or {})
    home = os.environ.get("RECKON_HOME")
    if home:
        forwarded.setdefault("RECKON_HOME", str(Path(home).expanduser().resolve()))
    return service.render_periodic_service_unit(
        description="retire finished crew run directories",
        exec_start=" ".join(shlex.quote(part) for part in argv),
        working_directory=working_directory,
        environment=forwarded,
    )


def render_retention_timer_unit(*, service: str = RETENTION_SERVICE_NAME) -> str:
    """Render the timer that activates the retention service hourly."""
    from reckon import service as service_module

    return service_module.render_periodic_timer_unit(
        description="run the crew run-directory retention sweep every hour",
        service=service,
        interval=RETENTION_INTERVAL,
        boot_delay=RETENTION_BOOT_DELAY,
    )


def install_retention_timer(
    executable: str | Path | None = None,
    *,
    directory: str | Path | None = None,
    run: Callable[[Sequence[str]], Any] | None = None,
) -> dict[str, Any]:
    """Install the retention service and its hourly timer, and start the timer."""
    from reckon import service

    return service.install_timer_units(
        RETENTION_SERVICE_NAME,
        render_retention_service_unit(executable),
        RETENTION_TIMER_NAME,
        render_retention_timer_unit(),
        directory=Path(directory) if directory is not None else None,
        run=run,
    )


USAGE = """\
usage: python -m reckon.crew.gc [--apply] [--limit N] [--project NAME] [--install-timer]
                              [--store-limit N] [--store-vacuum-pages N]
                              [--sweep-exec-identities]

Retire finished crew run directories across every mounted project. Without
--apply the pass reports what it would remove and removes nothing.
Store retirement defaults to 2,000 rows and 256 incremental compaction pages.
"""


def main(argv: Sequence[str] | None = None) -> int:
    """Run the retention pass; ``--install-timer`` installs the hourly timer.

    The entry point the installed service runs, and the command an operator
    copies to run a pass by hand. ``--help`` prints the usage and returns
    without removing anything, because asking what the command does must not be
    the same act as running it.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    apply = False
    install = False
    sweep_identities = False
    project: str | None = None
    limit = RETENTION_SWEEP_LIMIT
    store_limit = RETIREMENT_BATCH_SIZE
    store_vacuum_pages = INCREMENTAL_VACUUM_PAGES
    index = 0
    while index < len(args):
        flag = args[index]
        if flag == "--apply":
            apply = True
        elif flag == "--install-timer":
            install = True
        elif flag == "--sweep-exec-identities":
            sweep_identities = True
        elif flag in ("--help", "-h"):
            sys.stdout.write(USAGE)
            return 0
        elif flag == "--project":
            index += 1
            project = args[index] if index < len(args) else None
        elif flag in ("--limit", "--store-limit", "--store-vacuum-pages"):
            index += 1
            value = args[index] if index < len(args) else ""
            try:
                parsed = int(value)
            except ValueError:
                sys.stderr.write(f"limit must be an integer, not {value!r}\n")
                return 2
            if parsed < 1:
                sys.stderr.write(f"{flag} must be positive\n")
                return 2
            if flag == "--limit":
                limit = parsed
            elif flag == "--store-limit":
                store_limit = parsed
            else:
                store_vacuum_pages = parsed
        else:
            sys.stderr.write(f"unknown argument {flag!r}\n{USAGE}")
            return 2
        index += 1

    if sweep_identities:
        report = sweep_exec_identities(apply=apply)
        sys.stdout.write(json.dumps(report, indent=2, default=str) + "\n")
        return 0

    if install:
        result = install_retention_timer()
        sys.stdout.write(
            json.dumps({"changed": result["changed"], "timer": str(result["timer"])})
            + "\n"
        )
        return 0

    report = retention_sweep(
        project=project,
        apply=apply,
        limit=limit,
        store_limit=store_limit,
        store_vacuum_pages=store_vacuum_pages,
    )
    sys.stdout.write(json.dumps(report, indent=2, default=str) + "\n")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
